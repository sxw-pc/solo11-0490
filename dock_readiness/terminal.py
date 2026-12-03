"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, is_dataclass, replace
from datetime import datetime, timedelta
from fractions import Fraction
from itertools import product
import json
from typing import NamedTuple

from . import handover
from .cargo import Cargo, CargoLedger, Freight, Visit, text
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


class _Load(NamedTuple):
    """One physical load entry: an identified cargo or an unidentified pallet."""

    key: str
    cargo: Cargo | None = None
    pallet: object | None = None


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
        'relocate', 'acknowledge', 'sign_handover', 'reopen_handover', 'clear_bay',
        'depart', 'tally_group', 'identify_group',
    })

    _ISSUES = ('support_lift_off', 'front_support_overload', 'rear_support_overload')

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

    def _vehicle_loads(self, visit):
        """Physical entries currently on the deck, by their present whereabouts."""
        loads = [_Load(row.cargo.id, cargo=row.cargo)
                 for row in self._freight(visit) if row.state in ('on_vehicle', 'retained')]
        loads += [_Load(pallet.id, pallet=pallet)
                  for pallet in self._cargo.pallets.values()
                  if pallet.visit_id == visit.id and pallet.state == 'on_vehicle']
        return loads

    def _scenarios(self, loads):
        """One cargo list per still possible correspondence of the tally groups."""
        cargos = [load.cargo for load in loads if load.cargo is not None]
        pallets = [load.pallet for load in loads if load.pallet is not None]
        grouped = {}
        for pallet in pallets:
            grouped.setdefault(pallet.group_id, []).append(pallet)
        choices = []
        for group_id in sorted(grouped):
            matchings = self._cargo.groups[group_id].matchings()
            members = grouped[group_id]
            choices.append([{pallet.id: self._cargo.freight[matching[pallet.id]].cargo.mass_kg
                             for pallet in members}
                            for matching in matchings])
        scenarios = []
        for combination in product(*choices) if choices else [()]:
            masses = {}
            for choice in combination:
                masses.update(choice)
            scenarios.append(cargos + [Cargo(pallet.id, masses[pallet.id], pallet.position_mm)
                                       for pallet in pallets])
        return scenarios

    def _envelope(self, visit, loads):
        """Worst-case support reactions over every remaining correspondence."""
        fronts, rears, masses, issues = [], [], set(), set()
        for scenario in self._scenarios(loads):
            result = visit.profile.reactions(scenario)
            fronts.append(Fraction(result['front_kg']))
            rears.append(Fraction(result['rear_kg']))
            masses.add(result['mass_kg'])
            issues.update(result['issues'])
        return dict(front_kg=str(max(fronts)), rear_kg=str(max(rears)),
                    mass_kg=max(masses),
                    issues=[issue for issue in self._ISSUES if issue in issues])

    def _check_supports(self, visit, loads):
        result = self._envelope(visit, loads)
        if result['issues']:
            raise Rejected(*result['issues'])
        return result

    def _physical_item(self, visit, item_id):
        """Resolve a manifest or temporary ID to (pallet, freight, group)."""
        pallet = self._cargo.pallets.get(item_id)
        if pallet is not None:
            if pallet.visit_id != visit.id:
                raise ValueError('cargo belongs to another vehicle visit')
            if pallet.manifest is not None:
                return None, self._cargo.item(visit.id, pallet.manifest), None
            return pallet, None, self._cargo.groups[pallet.group_id]
        return None, self._cargo.item(visit.id, item_id), None

    def _pallet_max_mass(self, group, temp):
        return max(self._cargo.freight[matching[temp]].cargo.mass_kg
                   for matching in group.matchings())

    def _assignments(self, group):
        return [{temp: self._cargo.freight[manifest].cargo.mass_kg
                 for temp, manifest in matching.items()}
                for matching in group.matchings()]

    def _group_snapshot(self, group):
        return dict(group=group.snapshot(),
                    pallets=[self._cargo.pallets[temp].snapshot()
                             for temp in sorted(group.candidates)])

    def _visit_groups(self, visit):
        return [group for group in sorted(self._cargo.groups.values(),
                                          key=lambda group: group.id)
                if group.visit_id == visit.id]

    def _resolve_pallet(self, group, temp, evidence):
        """Fix an identified pallet's manifest line to its physical whereabouts."""
        pallet = self._cargo.pallets[temp]
        freight = self._cargo.freight[group.resolved()[temp]]
        cargo = replace(freight.cargo, position_mm=pallet.position_mm)
        freight.cargo = cargo
        freight.state = pallet.state
        freight.location = pallet.location
        freight.scan_evidence = evidence
        pallet.manifest = cargo.id
        pallet.state = 'retired'
        self._floor.resolve_pallet(group.id, temp, cargo)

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
        self._at(visit_id, at)
        return self._cargo.inspect(visit_id, item_id, passed, observation)

    def _do_tally_group(self, visit_id, group_id, witness, pallets, at):
        visit, at = self._at(visit_id, at)
        group = self._cargo.receive_group(visit_id, group_id, witness, pallets, at)
        self._floor.set_group(group_id, self._assignments(group))
        return self._group_snapshot(group)

    def _do_identify_group(self, visit_id, group_id, restrictions, evidence, at):
        visit, at = self._at(visit_id, at)
        if group_id not in self._cargo.groups:
            raise ValueError('unknown tally group')
        before = set(self._cargo.groups[group_id].resolved())
        group = self._cargo.narrow_group(visit_id, group_id, restrictions, evidence, at)
        self._floor.set_group(group_id, self._assignments(group))
        for temp in sorted(set(group.resolved()) - before):
            self._resolve_pallet(group, temp, evidence)
        return self._group_snapshot(group)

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
        pallet, freight, group = self._physical_item(visit, item_id)
        if any(row.state == 'declared' for row in self._freight(visit)):
            raise Rejected('count_entire_manifest_before_lifting')
        holder = pallet if pallet is not None else freight
        if holder.state != 'on_vehicle':
            raise Rejected('cargo_is_not_available_on_vehicle')
        if any(move.state in ('lifting', 'paused') for move in self._movements(visit)):
            raise Rejected('another_lift_is_unresolved_on_this_vehicle')
        current = self._vehicle_loads(visit)
        self._check_supports(visit, current)
        lifted_key = pallet.id if pallet is not None else freight.cargo.id
        after = self._check_supports(
            visit, [load for load in current if load.key != lifted_key])
        if pallet is None:
            cargo, mass, group_id, temp = freight.cargo, freight.cargo.mass_kg, None, None
        else:
            mass = self._pallet_max_mass(group, pallet.id)
            cargo = Cargo(pallet.id, mass, pallet.position_mm)
            group_id, temp = group.id, pallet.id
        self._floor.claim(movement_id, destination, cargo, group=group_id, pallet=temp)
        self._fleet.acquire(movement_id, unit_id, operator_id, mass, at)
        move = self._lifts.start(movement_id, visit_id, item_id, destination, at)
        holder.state, holder.location = 'in_motion', f'movement:{movement_id}'
        return dict(movement=move.snapshot(), remaining_vehicle=after)

    def _movement(self, movement_id, at):
        move = self._lifts.movements[movement_id]
        visit, at = self._at(move.visit_id, at)
        if move.state not in ('lifting', 'paused'):
            raise Rejected('movement_is_already_resolved')
        pallet, freight, group = self._physical_item(visit, move.item_id)
        return move, visit, pallet, freight, group, at

    def _item_mass(self, pallet, freight, group):
        if pallet is None:
            return freight.cargo.mass_kg
        return self._pallet_max_mass(group, pallet.id)

    def _do_pause_unload(self, movement_id, reason, at):
        move, visit, pallet, freight, group, at = self._movement(movement_id, at)
        return self._lifts.pause(movement_id, at, reason)

    def _do_reassign_unload(self, movement_id, unit_id, operator_id, evidence, at):
        move, visit, pallet, freight, group, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_resource_reassignment')
        self._fleet.reassign(movement_id, unit_id, operator_id,
                             self._item_mass(pallet, freight, group), at)
        move.events.append(dict(action='reassign', at=at, unit=unit_id,
                                operator=operator_id, evidence=text(evidence)))
        return move.snapshot()

    def _do_redirect_unload(self, movement_id, destination, evidence, at):
        move, visit, pallet, freight, group, at = self._movement(movement_id, at)
        if move.state != 'paused':
            raise Rejected('pause_movement_before_destination_change')
        self._floor.release_claim(movement_id)
        if pallet is None:
            self._floor.claim(movement_id, destination, freight.cargo)
        else:
            mass = self._pallet_max_mass(group, pallet.id)
            self._floor.claim(movement_id, destination,
                              Cargo(pallet.id, mass, pallet.position_mm),
                              group=group.id, pallet=pallet.id)
        move.destination = destination
        move.events.append(dict(action='redirect', at=at, destination=destination,
                                evidence=text(evidence)))
        return move.snapshot()

    def _do_finish_unload(self, movement_id, evidence, at):
        move, visit, pallet, freight, group, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, self._item_mass(pallet, freight, group), at)
        zone = self._floor.land(movement_id)
        holder = pallet if pallet is not None else freight
        holder.state, holder.location = 'on_floor', f'zone:{zone}'
        self._lifts.close(movement_id, at, 'landed', evidence)
        self._fleet.release(movement_id)
        return holder.snapshot()

    def _do_return_unload(self, movement_id, evidence, at):
        move, visit, pallet, freight, group, at = self._movement(movement_id, at)
        self._ready_at(visit, at)
        self._fleet.check_movement(movement_id, self._item_mass(pallet, freight, group), at)
        if pallet is None:
            load = _Load(freight.cargo.id, cargo=freight.cargo)
        else:
            load = _Load(pallet.id, pallet=pallet)
        self._check_supports(visit, self._vehicle_loads(visit) + [load])
        self._floor.release_claim(movement_id)
        holder = pallet if pallet is not None else freight
        holder.state, holder.location = 'on_vehicle', 'vehicle'
        self._lifts.close(movement_id, at, 'returned_to_vehicle', evidence)
        self._fleet.release(movement_id)
        return holder.snapshot()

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
        if visit.state != 'signed' or visit.bay_clear is None:
            raise Rejected('departure_requires_handover_and_bay_clearance')
        self._check_supports(visit, self._vehicle_loads(visit))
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
            return deepcopy(dict(visit=asdict(visit),
                                  cargo=[row.snapshot() for row in self._freight(visit)],
                                  movements=[move.snapshot() for move in self._movements(visit)],
                                  groups=[self._group_snapshot(group)
                                          for group in self._visit_groups(visit)],
                                  vehicle=self._envelope(visit, self._vehicle_loads(visit))))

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
            return [row.snapshot() for row in self._cargo.freight.values()
                    if row.state == 'accepted'
                    and row.cargo.id in self._floor.placements
                    and (zone := self._floor.placements[row.cargo.id]['zone']) not in self._floor.closed
                    and (zone_id is None or zone_id == zone)]
