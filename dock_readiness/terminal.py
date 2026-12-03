"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta
import json

from . import handover
from .cargo import CargoLedger, Freight, Visit, text
from .fleet import Fleet
from .lifting import LiftLedger
from .models import Status, Window, utc
from .service import Facility, Rejected
from .storage import Floor
from .transfer import Transfer, TransferLedger


def _json(value):
    if isinstance(value, datetime):
        return utc(value).isoformat()
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f'unsupported input value: {type(value).__name__}')


@dataclass(frozen=True)
class _Place:
    """A freight row reduced to what the two-support reaction model needs."""

    id: str
    mass_kg: int
    position_mm: int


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
        'relocate', 'acknowledge', 'sign_handover', 'reopen_handover', 'clear_bay', 'depart',
        'start_transfer', 'finish_transfer', 'return_transfer',
    })

    _ALIASES = {
        'transfer': 'start_transfer', 'begin_transfer': 'start_transfer',
        'land_transfer': 'finish_transfer', 'complete_transfer': 'finish_transfer',
        'cancel_transfer': 'return_transfer', 'abort_transfer': 'return_transfer',
    }

    _TRANSFER_ARGUMENTS = {
        'start_transfer': {
            'transfer_id': 'movement_id', 'cargo_id': 'item_id',
            'mobile_unit_id': 'unit_id', 'position': 'position_mm',
            'landing_position': 'position_mm', 'landing_position_mm': 'position_mm',
            'target_position': 'position_mm', 'target_position_mm': 'position_mm',
            'destination_position_mm': 'position_mm',
            'from_visit': 'source_visit_id', 'origin_visit': 'source_visit_id',
            'source_visit': 'source_visit_id',
            'to_visit': 'target_visit_id', 'destination_visit': 'target_visit_id',
            'receiving_visit': 'target_visit_id', 'receiving_visit_id': 'target_visit_id',
            'source_vehicle': 'source_vehicle_id',
            'target_vehicle': 'target_vehicle_id', 'receiving_vehicle': 'target_vehicle_id',
            'receiving_vehicle_id': 'target_vehicle_id',
            'receiver': 'target_driver_id', 'receiver_id': 'target_driver_id',
        },
        'finish_transfer': {
            'transfer_id': 'movement_id', 'receiver': 'driver_id',
            'receiver_id': 'driver_id', 'witness': 'witness_id',
            'transfer_witness': 'witness_id',
        },
        'return_transfer': {
            'transfer_id': 'movement_id', 'witness': 'witness_id',
            'transfer_witness': 'witness_id',
        },
    }

    def _normalize(self, action, arguments):
        names = self._TRANSFER_ARGUMENTS.get(action)
        if not names:
            return arguments
        normalized = dict(arguments)
        for alias, canonical in names.items():
            if alias in normalized and canonical not in normalized:
                normalized[canonical] = normalized.pop(alias)
        return normalized

    def __init__(self, docks, zones, units, operators):
        super().__init__(docks)
        self._cargo = CargoLedger()
        self._floor = Floor(zones)
        self._fleet = Fleet(tuple(units), tuple(operators))
        self._lifts = LiftLedger()
        self._transfers = TransferLedger()
        self._requests = {}

    def perform(self, action, request_id, **arguments):
        text(request_id, 'request ID')
        action = self._ALIASES.get(action, action)
        if action not in self._COMMANDS:
            raise ValueError('unknown freight command')
        arguments = self._normalize(action, arguments)
        payload = json.dumps(arguments, default=_json, sort_keys=True, allow_nan=False)
        with self._lock:
            previous = self._requests.get(request_id)
            if previous is not None:
                if previous[:2] != (action, payload):
                    raise Rejected('request_conflict')
                return deepcopy(previous[2])
            names = ('_cargo', '_floor', '_fleet', '_lifts', '_transfers', '_reservations',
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

    def _deck(self, visit, extra=(), exclude=()):
        """Physical freight on a deck, honouring confirmed landing positions.

        ``extra`` holds explicitly placed pallets (for instance one still in
        an open transfer).  Positions are never mutated here.
        """
        rows = [row for row in self._freight(visit) if row.state in ('on_vehicle', 'retained')]
        places = [_Place(row.cargo.id, row.cargo.mass_kg, row.effective_position_mm)
                  for row in rows if row.cargo.id not in exclude]
        places += [place for place in extra if place.id not in exclude]
        return places

    def _landing_place(self, transfer, source=False):
        item = self._cargo.item(transfer.source_visit_id, transfer.item_id)
        position = transfer.source_position_mm if source else transfer.position_mm
        return _Place(item.cargo.id, item.cargo.mass_kg, position)

    def _open_transfer(self, visit):
        for transfer in self._transfers.transfers.values():
            if transfer.state == 'lifting' and visit.id in (transfer.source_visit_id,
                                                            transfer.target_visit_id):
                return transfer
        return None

    def _check_transfer_landing(self, transfer, target_visit, target_booking,
                                exclude=()):
        """Re-check the receiving deck against its current actual freight.

        ``exclude`` removes freight that the check is evaluating as already
        gone (for example a pallet whose unload is about to be accepted).  The
        transferred pallet's position comes from the confirmed landing
        point, never from a shape match in a model object.
        """
        item = self._cargo.item(transfer.source_visit_id, transfer.item_id)
        physical = self._deck(target_visit, exclude=exclude)
        after = self._deck(target_visit, exclude=exclude, extra=[_Place(
            item.cargo.id, item.cargo.mass_kg, transfer.position_mm)])
        if transfer.position_mm > target_visit.profile.length_mm:
            raise Rejected('transfer_landing_outside_receiving_deck')
        for cargo in physical + after:
            if cargo.position_mm > target_visit.profile.length_mm:
                raise Rejected('cargo_lies_outside_receiving_deck')
        current = target_visit.profile.reactions(physical)
        if current['issues']:
            raise Rejected(*current['issues'])
        result = target_visit.profile.reactions(after)
        if result['issues']:
            raise Rejected(*result['issues'])
        if sum(row.mass_kg for row in after) > target_booking.task.mass:
            raise Rejected('receiving_vehicle_reserved_mass_exceeded')
        return result

    def _prepared(self, transfer):
        """What this transfer's landing would look like right now.

        Shared by the landing confirmation and the public status query so
        both agree on whether the confirmed landing point still holds.
        """
        target_visit = self._cargo.visit(transfer.target_visit_id, working=False)
        booking = self.get(transfer.target_reservation_id)
        return self._check_transfer_landing(transfer, target_visit, booking)

    def _transfer_destination(self, transfer):
        item = self._cargo.freight.get(transfer.item_id)
        pending = transfer.state == 'lifting'
        return dict(
            transfer=transfer.id, state='in_transfer' if pending else 'transferred',
            transfer_state=transfer.state,
            item=transfer.item_id,
            mass_kg=None if item is None else item.cargo.mass_kg,
            source_visit=transfer.source_visit_id, source_vehicle=transfer.source_vehicle_id,
            receiving_visit=transfer.target_visit_id,
            receiving_vehicle=transfer.target_vehicle_id,
            receiving_reservation=transfer.target_reservation_id,
            landing_position_mm=transfer.position_mm, target_position_mm=transfer.position_mm,
            from_position_mm=transfer.source_position_mm,
            pending_landing=pending)

    def _ready_for_transfer(self, visit, at, reservation_id, vehicle_id, driver_id, role):
        """Shared gate for the arrived, still-working, fully counted vehicle."""
        self._ready_at(visit, at)
        booking = self.get(reservation_id)
        if booking.status is not Status.OCCUPIED:
            raise Rejected(f'{role}_vehicle_no_longer_occupies_dock')
        if visit.reservation_id != reservation_id:
            raise Rejected(f'{role}_reservation_does_not_match_visit')
        if visit.vehicle_id != vehicle_id:
            raise Rejected(f'{role}_vehicle_does_not_match_visit')
        if driver_id != visit.driver_id:
            raise Rejected(f'{role}_driver_does_not_match_visit')
        if any(row.state == 'declared' for row in self._freight(visit)):
            raise Rejected('count_entire_manifest_before_lifting')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        return booking

    def _do_start_transfer(self, source_visit_id, target_visit_id, item_id, movement_id,
                           position_mm, unit_id, operator_id, at,
                           source_driver_id=None, target_driver_id=None,
                           source_vehicle_id=None, target_vehicle_id=None,
                           target_reservation_id=None):
        if any(value is None for value in (
                movement_id, item_id, unit_id, operator_id, at)):
            raise ValueError('transfer requires item, movement, unit, operator and time')
        from_at = utc(at)
        source_visit, at = self._at(source_visit_id, at)
        target_visit, _ = self._at(target_visit_id, from_at)
        if source_visit_id == target_visit_id:
            raise Rejected('transfer_requires_two_vehicles')
        if movement_id in self._transfers.transfers or movement_id in self._lifts.movements:
            raise Rejected('movement_id_already_exists')
        if target_reservation_id is None:
            target_reservation_id = target_visit.reservation_id
        source_vehicle_id = source_vehicle_id or source_visit.vehicle_id
        target_vehicle_id = target_vehicle_id or target_visit.vehicle_id
        source_driver_id = source_driver_id or source_visit.driver_id
        target_driver_id = target_driver_id or target_visit.driver_id
        self._ready_for_transfer(source_visit, from_at, source_visit.reservation_id,
                                 source_vehicle_id, source_driver_id, 'source')
        target_booking = self._ready_for_transfer(target_visit, from_at, target_reservation_id,
                                                 target_vehicle_id, target_driver_id, 'receiving')
        freight = self._cargo.item(source_visit_id, item_id)
        if freight.state != 'on_vehicle':
            raise Rejected('transfer_requires_freight_on_the_source_vehicle')
        if type(position_mm) is not int or position_mm < 0:
            raise ValueError('landing position must be a nonnegative integer millimetre')
        if position_mm > target_visit.profile.length_mm:
            raise Rejected('transfer_landing_outside_receiving_deck')
        if freight.cargo.mass_kg > target_booking.task.mass:
            raise Rejected('receiving_vehicle_reserved_mass_exceeded')
        if target_booking.task.length * 1000 < target_visit.profile.length_mm:
            raise Rejected('receiving_vehicle_reserved_length_too_small')
        self._check_supports(source_visit, self._deck(source_visit))
        self._check_supports(source_visit, self._deck(source_visit, exclude={item_id}))
        transfer = Transfer(movement_id, source_visit_id, target_visit_id, item_id, position_mm,
                            source_driver_id, target_driver_id, source_vehicle_id,
                            target_vehicle_id, target_reservation_id,
                            freight.effective_position_mm, from_at)
        self._check_transfer_landing(transfer, target_visit, target_booking)
        self._fleet.acquire(movement_id, unit_id, operator_id, freight.cargo.mass_kg, from_at)
        self._cargo.lift_to_transfer(source_visit_id, item_id, movement_id, position_mm)
        transfer.events.append(dict(action='lift', at=from_at,
                                    to=f'visit:{target_visit_id}', position_mm=position_mm))
        self._transfers.add(transfer)
        return transfer.snapshot()

    def _transfer(self, movement_id, at):
        transfer = self._transfers.get(movement_id)
        at = utc(at)
        source_visit = self._cargo.visit(transfer.source_visit_id, working=False)
        target_visit = self._cargo.visit(transfer.target_visit_id, working=False)
        if at < source_visit.last_action or at < target_visit.last_action:
            raise Rejected('freight_action_before_previous_action')
        if transfer.state != 'lifting':
            raise Rejected('transfer_is_already_resolved')
        return transfer, source_visit, target_visit, at

    def _do_finish_transfer(self, movement_id, driver_id=None, witness_id=None,
                            evidence=None, at=None):
        if driver_id is None or witness_id is None or at is None:
            raise ValueError('landing requires the receiving driver, a witness and time')
        transfer, source_visit, target_visit, at = self._transfer(movement_id, at)
        self._ready_at(source_visit, at)
        self._ready_at(target_visit, at)
        if driver_id != target_visit.driver_id:
            raise Rejected('landing_requires_receiving_driver_confirmation')
        if witness_id == target_visit.driver_id:
            raise Rejected('landing_requires_a_distinct_witness')
        if self._open_transfer(target_visit) is not transfer:
            raise Rejected('another_transfer_is_still_open_on_the_receiving_vehicle')
        if any(move.state in ('lifting', 'paused') for move in self._movements(target_visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        if any(row.state == 'declared' for row in self._freight(target_visit)):
            raise Rejected('count_entire_manifest_before_lifting')
        target_booking = self.get(transfer.target_reservation_id)
        if target_booking.status is not Status.OCCUPIED:
            raise Rejected('receiving_vehicle_no_longer_occupies_dock')
        self._fleet.check_movement(movement_id, self._cargo.item(
            transfer.source_visit_id, transfer.item_id).cargo.mass_kg, at)
        self._check_transfer_landing(transfer, target_visit, target_booking)
        transfer.state = 'landed'
        transfer.completed_at = at
        transfer.witness = text(witness_id, 'landing witness')
        transfer.events.append(dict(action='landed', at=at, driver=driver_id,
                                    witness=text(witness_id), evidence=text(evidence),
                                    position_mm=transfer.position_mm))
        self._cargo.land_transfer(transfer, target_visit.id)
        source_visit.last_action = max(source_visit.last_action, at)
        target_visit.last_action = max(target_visit.last_action, at)
        self._fleet.release(movement_id)
        return transfer.snapshot()

    def _do_return_transfer(self, movement_id, witness_id=None, evidence=None, at=None):
        if witness_id is None or at is None:
            raise ValueError('return requires a witness and time')
        transfer, source_visit, target_visit, at = self._transfer(movement_id, at)
        if text(witness_id, 'return witness') == source_visit.driver_id:
            raise Rejected('return_requires_a_distinct_witness')
        self._ready_at(source_visit, at)
        self._ready_at(target_visit, at)  # both vehicles must still be able to work
        self._fleet.check_movement(movement_id, self._cargo.item(
            transfer.source_visit_id, transfer.item_id).cargo.mass_kg, at)
        self._check_supports(source_visit, self._deck(source_visit, extra=[
            self._landing_place(transfer, source=True)]))
        transfer.state = 'returned'
        transfer.completed_at = at
        transfer.witness = text(witness_id, 'return witness')
        transfer.events.append(dict(action='returned_to_source', at=at,
                                    witness=text(witness_id), evidence=text(evidence),
                                    position_mm=transfer.source_position_mm))
        self._cargo.return_transfer(transfer)
        self._fleet.release(movement_id)
        return transfer.snapshot()

    def _transfer_destinations(self, visit):
        result = {}
        for transfer in self._transfers.transfers.values():
            if transfer.state != 'lifting':
                continue
            if transfer.source_visit_id == visit.id:
                row = self._cargo.freight[transfer.item_id]
                if row.state == 'in_transfer' and row.visit_id == visit.id:
                    result[transfer.item_id] = self._transfer_destination(transfer)
            elif transfer.target_visit_id == visit.id:
                row = self._cargo.freight[transfer.item_id]
                if row.state == 'in_transfer':
                    result[transfer.item_id] = self._transfer_destination(transfer)
        return result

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
        forced = {transfer.item_id: transfer for transfer in self._transfers.transfers.values()
                  if transfer.state == 'lifting' and transfer.target_visit_id == visit_id}
        for item_id in forced:
            if item_id in {item.id for item in cargo}:
                raise ValueError('cargo bound to this vehicle arrives by transfer')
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
        self._at(visit_id, at)
        return self._cargo.inspect(visit_id, item_id, passed, observation)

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
        if freight.state != 'on_vehicle' or freight.visit_id != visit_id:
            raise Rejected('cargo_is_not_available_on_vehicle')
        if any(transfer.state == 'lifting' and transfer.item_id == item_id
               for transfer in self._transfers.transfers.values()):
            raise Rejected('transfer_is_still_open_for_this_pallet')
        if movement_id in self._transfers.transfers:
            raise Rejected('movement_id_already_exists')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        current = self._deck(visit)
        self._check_supports(visit, current)
        after = self._deck(visit, exclude={item_id})
        self._check_supports(visit, after)
        landing = self._open_transfer(visit)
        if landing is not None and visit.id == landing.target_visit_id:
            target_booking = self.get(landing.target_reservation_id)
            self._check_transfer_landing(landing, visit, target_booking, exclude={item_id})
        if landing is not None and visit.id == landing.source_visit_id:
            # Moving another pallet must not make the source deck unable to
            # take its own outbound pallet back on a witnessed return.
            self._check_supports(visit, self._deck(visit, exclude={item_id})
                                 + [self._landing_place(landing, source=True)])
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
        self._check_supports(visit, self._deck(visit, extra=[_Place(
            freight.cargo.id, freight.cargo.mass_kg, freight.cargo.position_mm)]))
        self._floor.release_claim(movement_id)
        freight.state, freight.location = 'on_vehicle', 'vehicle'
        self._lifts.close(movement_id, at, 'returned_to_vehicle', evidence)
        self._fleet.release(movement_id)
        return freight.snapshot()

    def _do_relocate(self, visit_id, item_id, destination, evidence, at):
        self._at(visit_id, at)
        freight = self._cargo.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('relocation_requires_landed_cargo')
        self._floor.relocate(item_id, destination)
        freight.location = f'zone:{destination}'
        freight.observations.append(dict(relocated_to=destination, evidence=text(evidence), at=utc(at)))
        return freight.snapshot()

    def _do_acknowledge(self, visit_id, difference, driver_id, receiver_id, explanation, at):
        visit, at = self._at(visit_id, at)
        return handover.acknowledge(visit, difference, driver_id, receiver_id, explanation)

    def _do_sign_handover(self, visit_id, driver_id, receiver_id, at):
        visit, at = self._at(visit_id, at)
        targets = self._transfer_destinations(visit)
        for transfer in self._transfers.transfers.values():
            if transfer.state == 'lifting' and transfer.target_visit_id == visit_id:
                raise Rejected('transfer_requires_receiving_driver_landing_first')
        return handover.sign(visit, self._freight(visit), self._movements(visit),
                             driver_id, receiver_id, at, targets)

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
        if visit.state != 'signed' or visit.bay_clear is None:
            raise Rejected('departure_requires_handover_and_bay_clearance')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('freight_is_still_in_a_handling_movement')
        if any(transfer.state == 'lifting' and visit.id in (transfer.source_visit_id,
                                                            transfer.target_visit_id)
               for transfer in self._transfers.transfers.values()):
            raise Rejected('transfer_is_still_open_on_this_vehicle')
        self._check_supports(visit, self._deck(visit))
        booking = super().complete(visit.reservation_id, at)
        visit.state = 'departed'
        return dict(visit_id=visit.id, vehicle=visit.vehicle_id, departed_at=at,
                    reservation=asdict(booking), receipt=deepcopy(visit.handovers[-1]))

    def complete(self, reservation_id, at):
        with self._lock:
            if any(visit.reservation_id == reservation_id and visit.state != 'departed'
                   for visit in self._cargo.visits.values()):
                raise Rejected('freight_visit_requires_vehicle_departure')
            return super().complete(reservation_id, at)

    def visit_status(self, visit_id):
        with self._lock:
            visit = self._cargo.visit(visit_id, working=False)
            transfers = [transfer for transfer in self._transfers.transfers.values()
                         if visit.id in (transfer.source_visit_id, transfer.target_visit_id)]
            return deepcopy(dict(visit=asdict(visit),
                                  cargo=[row.snapshot() for row in self._freight(visit)],
                                  movements=[move.snapshot() for move in self._movements(visit)],
                                  transfers=[transfer.snapshot() for transfer in transfers],
                                  destinations=self._transfer_destinations(visit),
                                  vehicle=visit.profile.reactions(self._deck(visit))))

    def zone_status(self, zone_id):
        with self._lock:
            return deepcopy(self._floor.snapshot(zone_id))

    def transfer_status(self, movement_id):
        with self._lock:
            transfer = self._transfers.get(movement_id)
            result = transfer.snapshot()
            item = self._cargo.freight.get(transfer.item_id)
            result['cargo'] = None if item is None else item.snapshot()
            return deepcopy(result)

    def transfers(self):
        with self._lock:
            return deepcopy(self._transfers.all_snapshots())

    def landing_status(self, movement_id):
        """Whether the confirmed landing point can be honoured right now."""
        with self._lock:
            transfer = self._transfers.get(movement_id)
            if transfer.state != 'lifting':
                return deepcopy(dict(transfer=movement_id, state=transfer.state,
                                     landing_feasible=False))
            try:
                vehicle = self._prepared(transfer)
                feasible = True
            except (Rejected, ValueError) as error:
                vehicle = None
                feasible = False
                issues = list(getattr(error, 'issues', (str(error),)))
                return deepcopy(dict(transfer=movement_id, state=transfer.state,
                                     landing_feasible=False, issues=issues,
                                     vehicle=None))
            return deepcopy(dict(transfer=movement_id, state=transfer.state,
                                 landing_feasible=feasible, issues=[], vehicle=vehicle))

    def handling_status(self):
        with self._lock:
            return deepcopy(self._fleet.leases)

    def available_cargo(self, zone_id=None):
        with self._lock:
            if zone_id is not None:
                self._floor.zones[zone_id]
            return [row.snapshot() for row in self._cargo.freight.values()
                    if row.state == 'accepted'
                    and row.cargo.id in self._floor.placements
                    and (zone := self._floor.placements[row.cargo.id]['zone']) not in self._floor.closed
                    and (zone_id is None or zone_id == zone)]
