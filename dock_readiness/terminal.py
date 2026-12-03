"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
import json

from . import handover
from .cargo import (Cargo, CargoLedger, Freight, PartialGroup, PartialReceipt,
                    Visit, positive, text)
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


# Public entry for reporting the two numbered groups carved from one landed
# original pallet. ``partial_accept`` is the canonical name; the aliases keep
# the same atomic entry usable under the other natural command spellings.
_PARTIAL_REPORT_COMMANDS = frozenset({
    'partial_accept', 'partial_receipt', 'partial_receive', 'record_partial',
    'report_partial', 'accept_partial', 'partial_sign', 'partial_count',
})
_SPLIT_COMMANDS = frozenset({
    'confirm_split', 'split_pallet', 'record_split', 'split_partial',
    'witness_split', 'confirm_pallet_split', 'split_cargo',
})
_ACTION_ALIASES = {
    name: 'partial_accept' for name in _PARTIAL_REPORT_COMMANDS if name != 'partial_accept'
}
_ACTION_ALIASES.update({name: 'confirm_split' for name in _SPLIT_COMMANDS if name != 'confirm_split'})

_GOOD_ROLES = frozenset({
    'accepted', 'accept', 'good', 'qualified', 'ok', 'pass', 'passed',
    'receivable', '合格', '好货',
})
_QUARANTINE_ROLES = frozenset({
    'quarantined', 'quarantine', 'isolated', 'isolate', 'isolation', 'held',
    'hold', 'bad', 'damaged', 'damage', 'rejected', '隔离', '破损', '坏货',
})


def _pick(arguments, *names, default=None):
    for name in names:
        value = arguments.get(name)
        if value is not None:
            return value
    return default


def _classify_group_role(value):
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _GOOD_ROLES:
            return 'accepted'
        if token in _QUARANTINE_ROLES:
            return 'quarantined'
    return None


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
        *_PARTIAL_REPORT_COMMANDS, *_SPLIT_COMMANDS,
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
        dispatch_action = _ACTION_ALIASES.get(action, action)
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
                result = getattr(self, '_do_' + dispatch_action)(**arguments)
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
        visit, at = self._at(visit_id, at)
        if item_id in visit.partials:
            raise Rejected('partial_receipt_replaces_whole_pallet_inspection')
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
        self._at(visit_id, at)
        freight = self._cargo.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('relocation_requires_landed_cargo')
        self._floor.relocate(item_id, destination)
        freight.location = f'zone:{destination}'
        freight.observations.append(dict(relocated_to=destination, evidence=text(evidence), at=utc(at)))
        return freight.snapshot()

    def _known_station_ids(self):
        """Every numbered registry in this terminal; new group IDs must be fresh."""
        return (set(self._cargo.freight)
                | set(self._cargo.visits)
                | set(self._lifts.movements)
                | set(self._floor.zones)
                | set(self._floor.claims)
                | set(self._reservations)
                | set(self._docks)
                | set(self._fleet.units)
                | set(self._fleet.operators))

    def _normalize_partial_groups(self, arguments):
        """Return exactly two specs: one accepted group and one quarantined group.

        Accepts the explicit good/quarantine keyword pairs or a ``groups`` list
        of mappings/sequences describing ``(id, mass_kg, outcome)``.
        """
        specs = []
        raw_groups = _pick(arguments, 'groups', 'group_list', 'items', 'cargo_groups')
        if raw_groups is not None:
            if isinstance(raw_groups, (dict,)):
                raw_groups = list(raw_groups.values())
            for group in raw_groups:
                if isinstance(group, Cargo):
                    gid, mass, outcome = group.id, group.mass_kg, None
                elif isinstance(group, (tuple, list)):
                    if len(group) != 3:
                        raise ValueError('partial group must be (id, mass_kg, outcome)')
                    gid, mass, outcome = group
                elif is_dataclass(group):
                    gid = getattr(group, 'id', None) or getattr(group, 'group_id', None)
                    mass = getattr(group, 'mass_kg', None)
                    if mass is None:
                        mass = getattr(group, 'mass', None)
                    outcome = (getattr(group, 'outcome', None) or getattr(group, 'conclusion', None)
                               or getattr(group, 'role', None) or getattr(group, 'state', None)
                               or getattr(group, 'quality', None))
                elif isinstance(group, dict):
                    gid = group.get('id') or group.get('group_id') or group.get('number')
                    mass = group.get('mass_kg', group.get('mass',
                                  group.get('weight_kg', group.get('weight'))))
                    outcome = (group.get('outcome') or group.get('conclusion')
                               or group.get('role') or group.get('state') or group.get('quality'))
                else:
                    raise ValueError('unsupported partial group description')
                role = _classify_group_role(outcome) if outcome is not None else None
                specs.append(dict(id=text(gid, 'group ID'), mass_kg=mass, role=role))
        good_id = _pick(arguments, 'good_id', 'accepted_id', 'good_group_id',
                        'qualified_id', 'good_group', 'good_number')
        good_mass = _pick(arguments, 'good_mass_kg', 'good_mass', 'accepted_mass_kg',
                           'good_kg', 'good_weight_kg')
        bad_id = _pick(arguments, 'quarantine_id', 'quarantined_id', 'isolated_id',
                        'isolation_id', 'bad_id', 'damaged_id', 'bad_group_id', 'bad_number')
        bad_mass = _pick(arguments, 'quarantine_mass_kg', 'quarantine_mass',
                         'quarantined_mass_kg', 'isolated_mass_kg', 'isolated_mass',
                         'isolation_mass_kg', 'bad_mass_kg', 'bad_mass',
                         'damaged_mass_kg', 'bad_kg')
        if good_id is not None or good_mass is not None:
            specs.append(dict(id=good_id, mass_kg=good_mass, role='accepted'))
        if bad_id is not None or bad_mass is not None:
            specs.append(dict(id=bad_id, mass_kg=bad_mass, role='quarantined'))
        if len(specs) != 2:
            raise Rejected('partial_receipt_requires_exactly_two_groups')
        for spec in specs:
            spec['mass_kg'] = positive(spec['mass_kg'], 'group mass')
            spec['id'] = text(spec['id'], 'group ID')
            if spec['role'] is None:
                raise Rejected('partial_group_outcome_must_be_accepted_or_quarantined')
        if {spec['role'] for spec in specs} != {'accepted', 'quarantined'}:
            raise Rejected('partial_receipt_needs_one_accepted_and_one_quarantined_group')
        if specs[0]['id'] == specs[1]['id']:
            raise Rejected('partial_group_ids_must_be_distinct')
        known = self._known_station_ids()
        for spec in specs:
            if spec['id'] in known:
                raise Rejected('group_id_already_registered', spec['id'])
        return specs

    def _do_partial_accept(self, **arguments):
        visit_id = text(_pick(arguments, 'visit_id', 'visit'), 'visit ID')
        at = utc(_pick(arguments, 'at', 'timestamp', 'time'))
        # The report is only open while the handover itself is still unsigned.
        visit, at = self._at(visit_id, at)
        parent_id = text(_pick(arguments, 'item_id', 'pallet_id', 'original_item_id',
                               'original_id', 'parent_id', 'cargo_id'), 'original pallet ID')
        evidence = text(_pick(arguments, 'evidence', 'count_evidence',
                              'evidence_text', 'on_site_evidence', 'proof'),
                        'on-site count evidence')
        specs = self._normalize_partial_groups(arguments)
        parent = self._cargo.item(visit_id, parent_id)
        if parent.state not in ('on_floor', 'accepted', 'quarantined'):
            raise Rejected('partial_receipt_requires_landed_original_pallet')
        if parent_id in visit.partials:
            raise Rejected('original_pallet_already_partially_received')
        placement = self._floor.placements.get(parent_id)
        if placement is None:
            raise Rejected('original_pallet_has_no_floor_placement')
        total_mass = sum(spec['mass_kg'] for spec in specs)
        if total_mass != parent.cargo.mass_kg:
            raise Rejected('partial_group_mass_sum_mismatch',
                           f'groups_total_kg={total_mass}',
                           f'original_mass_kg={parent.cargo.mass_kg}')
        zone_id = placement['zone']
        group_rows = []
        for spec in specs:
            cargo = Cargo(spec['id'], spec['mass_kg'], parent.cargo.position_mm,
                          hazard=parent.cargo.hazard, pallet_spaces=1)
            accepted = spec['role'] == 'accepted'
            row = Freight(cargo, visit_id,
                          state='accepted' if accepted else 'quarantined',
                          location=f'zone:{zone_id}',
                          condition='accepted' if accepted else 'held',
                          parent_id=parent_id)
            row.observations.append(dict(action='partial_accept', of=parent_id,
                                         role=spec['role'], evidence=evidence, at=at))
            self._cargo.freight[cargo.id] = row
            group_rows.append(row)
        visit.cargo_ids = tuple(visit.cargo_ids) + tuple(spec['id'] for spec in specs)
        parent.state = 'partial_received'
        parent.condition = 'partially_received'
        parent.observations.append(dict(action='partial_receipt',
                                        groups=[spec['id'] for spec in specs],
                                        evidence=evidence, at=at))
        receipt = PartialReceipt(
            parent_id=parent_id, visit_id=visit_id, evidence=evidence, reported_at=at,
            groups=tuple(PartialGroup(id=spec['id'], mass_kg=spec['mass_kg'],
                                      role=spec['role'], conclusion=spec['role'],
                                      parent_id=parent_id) for spec in specs))
        visit.partials[parent_id] = receipt
        isolated = next(spec for spec in specs if spec['role'] == 'quarantined')
        # The damaged/isolated kilograms are a quality difference the driver and
        # receiver must jointly acknowledge before the handover can be signed.
        visit.discrepancies[f'quality:{isolated["id"]}'] = dict(
            kind='quality', item=isolated['id'], evidence=evidence, acknowledgement=None,
            partial_of=parent_id, mass_kg=isolated['mass_kg'])
        return dict(action='partial_accept', visit_id=visit_id, parent_item_id=parent_id,
                    zone=zone_id, partial=receipt.snapshot(),
                    cargo=[row.snapshot() for row in [parent, *group_rows]])

    def _resolve_partial(self, visit, key):
        receipt = visit.partials.get(key)
        if receipt is not None:
            return receipt
        for candidate in visit.partials.values():
            if any(group.id == key for group in candidate.groups):
                return candidate
        return None

    def _do_confirm_split(self, **arguments):
        visit_id = text(_pick(arguments, 'visit_id', 'visit'), 'visit ID')
        at = utc(_pick(arguments, 'at', 'timestamp', 'time'))
        # A split may be witnessed before signing or after the driver has left,
        # because the shared-pallet receipt stays valid until the physical split.
        visit, at = self._at(visit_id, at, working=False)
        key = text(_pick(arguments, 'item_id', 'pallet_id', 'original_item_id',
                         'original_id', 'parent_id', 'cargo_id', 'partial_id'),
                   'original pallet ID')
        witness = text(_pick(arguments, 'witness', 'witness_id', 'split_witness',
                             'confirmed_by', 'witnessed_by', 'marshal'),
                       'split witness')
        evidence = text(_pick(arguments, 'evidence', 'split_evidence', 'proof', 'note'),
                        'split evidence')
        if witness == visit.driver_id:
            raise Rejected('split_requires_terminal_witness')
        receipt = self._resolve_partial(visit, key)
        if receipt is None:
            raise Rejected('partial_receipt_not_found')
        if receipt.split is not None:
            raise Rejected('partial_pallet_already_split')
        group_cargos = [self._cargo.freight[group.id].cargo for group in receipt.groups]
        # Same capacity ledger as a lift: active claims for in-transit pallets
        # reserve the last spaces and therefore block the split until they land
        # or are returned to the vehicle.
        zone_id = self._floor.split_placement(receipt.parent_id, group_cargos)
        split_record = dict(witness=witness, evidence=evidence, at=at, zone=zone_id,
                           parent=receipt.parent_id,
                           pallets=[group.id for group in receipt.groups], pallet_spaces=2)
        receipt.split = split_record
        for group in receipt.groups:
            row = self._cargo.freight[group.id]
            row.observations.append(dict(action='split', witness=witness,
                                          evidence=evidence, at=at, zone=zone_id))
        self._cargo.freight[receipt.parent_id].observations.append(
            dict(action='split_groups', witness=witness, evidence=evidence, at=at, zone=zone_id))
        return dict(action='confirm_split', visit_id=visit_id,
                    partial=receipt.snapshot(), zone=self.zone_status(zone_id))

    def _do_acknowledge(self, visit_id, difference, driver_id, receiver_id, explanation, at):
        visit, at = self._at(visit_id, at)
        return handover.acknowledge(visit, difference, driver_id, receiver_id, explanation)

    def _do_sign_handover(self, visit_id, driver_id, receiver_id, at):
        visit, at = self._at(visit_id, at)
        return handover.sign(visit, self._freight(visit), self._movements(visit),
                             driver_id, receiver_id, at, partials=visit.partials)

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
        self._check_supports(visit, self._on_vehicle(visit))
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
            visit_dict = asdict(visit)
            # Use the normalized snapshots (groups as lists) inside the visit
            # record as well as the convenience top-level ``partials`` list.
            visit_dict['partials'] = {
                parent_id: receipt.snapshot()
                for parent_id, receipt in visit.partials.items()}
            return deepcopy(dict(visit=visit_dict,
                                  cargo=[row.snapshot() for row in self._freight(visit)],
                                  movements=[move.snapshot() for move in self._movements(visit)],
                                  partials=[receipt.snapshot() for receipt in visit.partials.values()],
                                  vehicle=visit.profile.reactions(self._on_vehicle(visit))))

    def partial_status(self, visit_id=None):
        with self._lock:
            if visit_id is not None:
                visit = self._cargo.visit(visit_id, working=False)
                return deepcopy([receipt.snapshot() for receipt in visit.partials.values()])
            return deepcopy([receipt.snapshot()
                             for visit in self._cargo.visits.values()
                             for receipt in visit.partials.values()])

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
