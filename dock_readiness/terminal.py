"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
import json

from . import handover
from .cargo import CargoLedger, Freight, Visit, text
from .fleet import Fleet
from .lifting import LiftLedger
from .models import Status, Window, utc
from .service import Facility, Rejected
from .storage import Floor


def _json(value):
    if isinstance(value, datetime):
        return utc(value).isoformat()
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'unsupported input value: {type(value).__name__}')


class Terminal(Facility):
    """One shared in-process facility; original Facility methods stay available.

    Freight commands are atomic under the same lock as reservations. Requests
    replay their saved response; failed commands leave no partial physical state.
    State lasts for this Terminal instance, just as original reservations do.
    """

    _COMMANDS = frozenset({
        'open_visit', 'scan', 'shortage', 'retain', 'inspect_cargo', 'close_zone',
        'reopen_zone', 'inspect_mobile', 'start_unload', 'pause_unload',
        'reassign_unload', 'redirect_unload', 'finish_unload', 'return_unload',
        'relocate', 'relocate_handover', 'acknowledge', 'sign_handover',
        'reopen_handover', 'clear_bay', 'depart', 'early_depart', 'early_release',
    })

    def __init__(self, docks, zones, units, operators):
        super().__init__(docks)
        self._cargo = CargoLedger()
        self._floor = Floor(zones)
        self._fleet = Fleet(tuple(units), tuple(operators))
        self._lifts = LiftLedger()
        self._requests = {}

    def perform(self, action, request_id, **arguments):
        text(request_id, 'request ID')
        if action not in self._COMMANDS:
            raise ValueError('unknown freight command')
        payload = json.dumps(arguments, default=_json, sort_keys=True, allow_nan=False)
        with self._lock:
            previous = self._requests.get(request_id)
            if previous is not None:
                if previous[:2] != (action, payload):
                    raise Rejected('request_conflict')
                return deepcopy(previous[2])
            names = ('_cargo', '_floor', '_fleet', '_lifts', '_reservations',
                     '_occupied', '_last_completion')
            before = {name: deepcopy(getattr(self, name)) for name in names}
            try:
                result = getattr(self, '_do_' + action)(**arguments)
            except BaseException:
                for name, value in before.items():
                    setattr(self, name, value)
                raise
            self._requests[request_id] = (action, payload, deepcopy(result))
            return deepcopy(result)

    def _at(self, visit_id, at, working=True):
        at = utc(at)
        visit = self._cargo.visit(visit_id, working)
        if at < visit.last_action:
            raise Rejected('freight_action_before_previous_action')
        visit.last_action = at
        return visit, at

    def _freight(self, visit):
        return [self._cargo.freight[key] for key in visit.cargo_ids]

    def _movements(self, visit):
        return [move for move in self._lifts.movements.values() if move.visit_id == visit.id]

    def _ready_at(self, visit, at):
        booking = self.get(visit.reservation_id)
        if booking.status is not Status.OCCUPIED:
            raise Rejected('vehicle_no_longer_occupies_dock')
        decision = self._assess(booking.dock_id, booking.task,
                                Window(at, at + timedelta(microseconds=1)), at)
        if not decision.ready:
            raise Rejected(*decision.issues)

    def _check_supports(self, visit, cargo):
        result = visit.profile.reactions(cargo)
        if result['issues']:
            raise Rejected(*result['issues'])
        return result

    def _on_vehicle(self, visit):
        return [row.cargo for row in self._freight(visit)
                if row.state in ('on_vehicle', 'retained')]

    def _do_open_visit(self, reservation_id, visit_id, vehicle_id, driver_id,
                       expected_seal, observed_seal, profile, cargo, at):
        at = utc(at)
        booking = self.get(reservation_id)
        if booking.status is not Status.OCCUPIED or at < booking.arrived_at:
            raise Rejected('visit_requires_arrived_vehicle')
        if visit_id in self._cargo.visits:
            raise ValueError('visit ID already exists')
        if any(visit.reservation_id == reservation_id for visit in self._cargo.visits.values()):
            raise ValueError('reservation already has a freight visit')
        if any(visit.vehicle_id == vehicle_id and visit.state != 'departed'
               for visit in self._cargo.visits.values()):
            raise Rejected('vehicle_already_at_another_dock')
        cargo = tuple(cargo)
        if not cargo or len({item.id for item in cargo}) != len(cargo):
            raise ValueError('manifest requires distinct cargo IDs')
        if profile.length_mm > booking.task.length * 1000:
            raise ValueError('vehicle profile exceeds reserved envelope')
        if profile.tare_kg + sum(item.mass_kg for item in cargo) > booking.task.mass:
            raise ValueError('manifest gross mass exceeds the reserved vehicle mass')
        for item in cargo:
            if item.id in self._cargo.freight:
                raise ValueError('cargo ID is already registered')
            if item.position_mm > profile.length_mm:
                raise ValueError('cargo lies outside the vehicle deck')
        visit = Visit(text(visit_id), reservation_id, text(vehicle_id), text(driver_id),
                      text(expected_seal), text(observed_seal), tuple(item.id for item in cargo),
                      profile, last_action=at)
        if expected_seal != observed_seal:
            visit.discrepancies['seal'] = dict(kind='seal', expected=expected_seal,
                                               observed=observed_seal, acknowledgement=None)
        self._cargo.visits[visit_id] = visit
        for item in cargo:
            self._cargo.freight[item.id] = Freight(item, visit_id)
        return self.visit_status(visit_id)

    def _do_scan(self, visit_id, item_id, evidence, at):
        self._at(visit_id, at)
        return self._cargo.scan(visit_id, item_id, evidence)

    def _do_shortage(self, visit_id, item_id, evidence, at):
        self._at(visit_id, at)
        return self._cargo.shortage(visit_id, item_id, evidence)

    def _do_retain(self, visit_id, item_id, reason, at):
        self._at(visit_id, at)
        return self._cargo.retain(visit_id, item_id, reason)

    def _do_inspect_cargo(self, visit_id, item_id, passed, observation, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state not in ('working', 'early_departed'):
            raise ValueError('visit is not open for cargo operations')
        return self._cargo.inspect(visit, item_id, passed, observation)

    def _do_close_zone(self, zone_id, reason):
        self._floor.close_zone(zone_id, reason)
        return self.zone_status(zone_id)

    def _do_reopen_zone(self, zone_id, evidence):
        self._floor.reopen_zone(zone_id, evidence)
        return self.zone_status(zone_id)

    def _do_inspect_mobile(self, unit_id, at, expires, passed, evidence):
        self._fleet.inspect(unit_id, at, expires, passed, evidence)
        return dict(unit=unit_id, at=utc(at), passed=passed)

    def _do_start_unload(self, visit_id, item_id, movement_id, destination,
                         unit_id, operator_id, at):
        visit, at = self._at(visit_id, at)
        self._ready_at(visit, at)
        freight = self._cargo.item(visit_id, item_id)
        if any(row.state == 'declared' for row in self._freight(visit)):
            raise Rejected('count_entire_manifest_before_lifting')
        if freight.state != 'on_vehicle':
            raise Rejected('cargo_is_not_available_on_vehicle')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        current = self._on_vehicle(visit)
        self._check_supports(visit, current)
        after = self._check_supports(visit, [item for item in current if item.id != item_id])
        self._floor.claim(movement_id, destination, freight.cargo)
        self._fleet.acquire(movement_id, unit_id, operator_id, freight.cargo.mass_kg, at)
        move = self._lifts.start(movement_id, visit_id, item_id, destination, at)
        freight.state, freight.location = 'in_motion', f'movement:{movement_id}'
        return dict(movement=move.snapshot(), remaining_vehicle=after)

    def _movement(self, movement_id, at):
        move = self._lifts.movements[movement_id]
        visit, at = self._at(move.visit_id, at)
        if move.state not in ('lifting', 'paused'):
            raise Rejected('movement_is_already_resolved')
        freight = self._cargo.item(visit.id, move.item_id)
        return move, visit, freight, at

    def _do_pause_unload(self, movement_id, reason, at):
        move, visit, freight, at = self._movement(movement_id, at)
        return self._lifts.pause(movement_id, at, reason)

    def _do_reassign_unload(self, movement_id, unit_id, operator_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_resource_reassignment')
        self._fleet.reassign(movement_id, unit_id, operator_id, freight.cargo.mass_kg, at)
        move.events.append(dict(action='reassign', at=at, unit=unit_id,
                                operator=operator_id, evidence=text(evidence)))
        return move.snapshot()

    def _do_redirect_unload(self, movement_id, destination, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_destination_change')
        self._floor.release_claim(movement_id)
        self._floor.claim(movement_id, destination, freight.cargo)
        move.destination = destination
        move.events.append(dict(action='redirect', at=at, destination=destination,
                                evidence=text(evidence)))
        return move.snapshot()

    def _do_finish_unload(self, movement_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, freight.cargo.mass_kg, at)
        zone = self._floor.land(movement_id)
        freight.state, freight.location = 'on_floor', f'zone:{zone}'
        self._lifts.close(movement_id, at, 'landed', evidence)
        self._fleet.release(movement_id)
        return freight.snapshot()

    def _do_return_unload(self, movement_id, evidence, at):
        move, visit, freight, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, freight.cargo.mass_kg, at)
        self._check_supports(visit, self._on_vehicle(visit) + [freight.cargo])
        self._floor.release_claim(movement_id)
        freight.state, freight.location = 'on_vehicle', 'vehicle'
        self._lifts.close(movement_id, at, 'returned_to_vehicle', evidence)
        self._fleet.release(movement_id)
        return freight.snapshot()

    def _do_relocate(self, visit_id, item_id, destination, evidence, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state == 'early_departed':
            raise Rejected('pending_handover_move_uses_relocate_handover')
        if visit.state != 'working':
            raise ValueError('visit is not open for cargo operations')
        freight = self._cargo.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('relocation_requires_landed_cargo')
        self._floor.relocate(item_id, destination)
        freight.location = f'zone:{destination}'
        freight.observations.append(dict(relocated_to=destination, evidence=text(evidence), at=utc(at)))
        return freight.snapshot()

    def _do_relocate_handover(self, visit_id, item_id, destination, witness, evidence, at):
        """Witnessed whole-pallet move of cargo still awaiting the early-release sign.

        The move is checked against the same Floor occupancy rules as every other
        relocation and is appended to the departure record as a custody chain link
        (cargo id, origin, destination, station witness). The original departure
        destinations stay frozen in ``early_release['cargo']``.
        """
        visit, at = self._at(visit_id, at, working=False)
        if visit.state != 'early_departed' or visit.early_release is None:
            raise Rejected('handover_relocation_requires_pending_early_release')
        witness = text(witness, 'custody witness')
        evidence = text(evidence, 'relocation evidence')
        if witness == visit.driver_id:
            raise Rejected('handover_relocation_requires_station_witness')
        destination = text(destination, 'destination zone')
        freight = self._cargo.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('relocation_requires_landed_cargo')
        try:
            origin = self._floor.placements[item_id]['zone']
        except KeyError:
            raise Rejected('relocation_requires_landed_cargo')
        if destination == origin:
            raise Rejected('relocation_requires_different_zone')
        # Existing zone rules verify the real occupancy: open zone, hazard mix,
        # mass and pallet-space capacity. A failure raises before any ledger write
        # and the perform() rollback leaves the chain untouched.
        self._floor.relocate(item_id, destination)
        freight.location = f'zone:{destination}'
        link = dict(cargo_id=item_id, from_zone=origin, to_zone=destination,
                    witness=witness, evidence=evidence, at=at)
        visit.early_release['relocations'].append(link)
        freight.observations.append(dict(relocated_to=destination, evidence=evidence,
                                          witness=witness, at=at, chained='early_release'))
        return dict(relocation=deepcopy(link), cargo=freight.snapshot(),
                    origin_zone=origin, destination_zone=destination,
                    destination_status=self.zone_status(destination))

    def _do_acknowledge(self, visit_id, difference, driver_id, receiver_id, explanation, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state not in ('working', 'early_departed'):
            raise ValueError('visit is not open for cargo operations')
        return handover.acknowledge(visit, difference, driver_id, receiver_id, explanation)

    def _do_sign_handover(self, visit_id, driver_id, receiver_id, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state not in ('working', 'early_departed'):
            raise ValueError('visit is not awaiting handover')
        return handover.sign(visit, self._freight(visit), self._movements(visit),
                             driver_id, receiver_id, at)

    def _do_reopen_handover(self, visit_id, reason, at):
        visit, at = self._at(visit_id, at, working=False)
        return handover.reopen(visit, at, reason)

    def _do_clear_bay(self, visit_id, witness, evidence, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.state != 'signed' or visit.bay_clear is not None:
            raise Rejected('bay_clearance_requires_signed_handover')
        if witness == visit.driver_id:
            raise Rejected('bay_clearance_requires_terminal_witness')
        visit.bay_clear = dict(witness=text(witness), evidence=text(evidence), at=at)
        return dict(visit.bay_clear)

    def _do_depart(self, visit_id, at):
        visit, at = self._at(visit_id, at, working=False)
        if visit.early_release is not None:
            raise Rejected('visit_already_released_early')
        if visit.state != 'signed' or visit.bay_clear is None:
            raise Rejected('departure_requires_handover_and_bay_clearance')
        self._check_supports(visit, self._on_vehicle(visit))
        booking = super().complete(visit.reservation_id, at)
        visit.state = 'departed'
        return dict(visit_id=visit.id, vehicle=visit.vehicle_id, departed_at=at,
                    reservation=asdict(booking), receipt=deepcopy(visit.handovers[-1]))

    def _early_departure_ready(self, visit):
        """Every manifest line must have a physical landing or a shortage record.

        A scanned pallet still on the vehicle (including retained freight), an
        uncounted declared line, or any unresolved lift (lifting/paused) blocks
        the witnessed early release, regardless of the officer's clearance claim.
        """
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('early_release_unresolved_lift')
        rows = self._freight(visit)
        for row in rows:
            if row.state == 'declared':
                raise Rejected('early_release_manifest_item_uncounted')
            if row.state in ('on_vehicle', 'retained', 'in_motion'):
                raise Rejected('early_release_vehicle_not_empty')
            if row.state not in ('on_floor', 'accepted', 'quarantined', 'shortage'):
                raise Rejected('early_release_cargo_disposition_unresolved')

    def _do_early_depart(self, visit_id, witness, evidence, at):
        """Release an already-empty vehicle under a duty-officer witness.

        The reservation goes through the same Facility completion as the normal
        depart path, so the dock occupancy and the recorded completion time are
        released for the next appointment's arrival checks. The handover and both
        signatures stay pending; landed cargo remains under yard custody and is
        hidden from ``available_cargo`` until the receipt is signed.
        """
        visit, at = self._at(visit_id, at, working=False)
        if visit.state != 'working' or visit.early_release is not None:
            raise Rejected('early_release_requires_open_visit')
        witness = text(witness, 'terminal witness')
        evidence = text(evidence, 'clearance evidence')
        if witness == visit.driver_id:
            raise Rejected('early_release_requires_terminal_witness')
        self._early_departure_ready(visit)
        # Evidence captured at the actual departure instant: station witness other
        # than the driver, actual time, and one physical destination per manifest
        # line. This snapshot is never rewritten by later relocations or signing.
        cargo_destinations = {
            row.cargo.id: dict(state=row.state, location=row.location)
            for row in self._freight(visit)
        }
        release = dict(
            kind='witnessed_early_departure',
            visit_id=visit.id,
            vehicle_id=visit.vehicle_id,
            driver_id=visit.driver_id,
            witness=witness,
            evidence=evidence,
            departed_at=at,
            cargo=cargo_destinations,
            relocations=[],
        )
        visit.early_release = release
        # The officer's clearance is the bay-clearance evidence for this release;
        # it also keeps the signed-after-departure handover from being reopened.
        visit.bay_clear = dict(witness=witness, evidence=evidence, at=at,
                               via='early_depart')
        visit.state = 'early_departed'
        booking = super().complete(visit.reservation_id, at)
        return dict(visit_id=visit.id, vehicle=visit.vehicle_id, departed_at=at,
                    witness=witness, pending_sign=True,
                    reservation=asdict(booking), release=deepcopy(release))

    # Descriptive alias for callers that name the business step "early release".
    _do_early_release = _do_early_depart

    def complete(self, reservation_id, at):
        with self._lock:
            if any(visit.reservation_id == reservation_id and visit.state != 'departed'
                   for visit in self._cargo.visits.values()):
                raise Rejected('freight_visit_requires_vehicle_departure')
            return super().complete(reservation_id, at)

    def visit_status(self, visit_id):
        with self._lock:
            visit = self._cargo.visit(visit_id, working=False)
            return deepcopy(dict(visit=asdict(visit),
                                  cargo=[row.snapshot() for row in self._freight(visit)],
                                  movements=[move.snapshot() for move in self._movements(visit)],
                                  vehicle=visit.profile.reactions(self._on_vehicle(visit))))

    def zone_status(self, zone_id):
        with self._lock:
            return deepcopy(self._floor.snapshot(zone_id))

    def handling_status(self):
        with self._lock:
            return deepcopy(self._fleet.leases)

    def available_cargo(self, zone_id=None):
        with self._lock:
            if zone_id is not None:
                self._floor.zones[zone_id]
            pending_sign = {visit.id for visit in self._cargo.visits.values()
                            if visit.state == 'early_departed'}
            return [row.snapshot() for row in self._cargo.freight.values()
                    if row.state == 'accepted'
                    and row.visit_id not in pending_sign
                    and row.cargo.id in self._floor.placements
                    and (zone := self._floor.placements[row.cargo.id]['zone']) not in self._floor.closed
                    and (zone_id is None or zone_id == zone)]
