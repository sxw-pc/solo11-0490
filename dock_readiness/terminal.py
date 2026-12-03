"""A freight terminal using the original booking service and physical work ledgers."""

from copy import deepcopy
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
import json

from . import handover, relocation
from .cargo import CargoLedger, Freight, Visit, text
from .fleet import Fleet
from .lifting import LiftLedger
from .models import Status, Window, utc
from .service import Facility, Rejected
from .storage import Floor
from .relocation import (
    POLICY_CLEAR_SOURCE,
    POLICY_MIN_MOVES,
    RelocationLedger,
    RelocationMove,
    build_plan,
    coerce_routes,
)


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
        'relocate', 'acknowledge', 'sign_handover', 'reopen_handover', 'clear_bay', 'depart',
        'open_relocation_order', 'confirm_relocation_move', 'complete_relocation_order',
        'suspend_relocation_order', 'resume_relocation_order', 'plan_relocation',
    })

    # Conventional spellings accepted through the same perform entry. Every
    # alias resolves to one canonical command before dispatch and replay.
    _ACTION_ALIASES = {
        # Open an emergency relocation order.
        'open_emergency_move': 'open_relocation_order',
        'open_emergency_relocation': 'open_relocation_order',
        'create_emergency_move': 'open_relocation_order',
        'create_emergency_relocation': 'open_relocation_order',
        'create_relocation': 'open_relocation_order',
        'create_relocation_order': 'open_relocation_order',
        'open_relocation': 'open_relocation_order',
        'register_relocation': 'open_relocation_order',
        'register_emergency_move': 'open_relocation_order',
        'start_relocation': 'open_relocation_order',
        'start_emergency_move': 'open_relocation_order',
        'open_move_order': 'open_relocation_order',
        'create_move_order': 'open_relocation_order',
        'open_move': 'open_relocation_order',
        'open_emergency': 'open_relocation_order',
        'create_emergency': 'open_relocation_order',
        'start_emergency': 'open_relocation_order',
        'register_emergency': 'open_relocation_order',
        # Confirm one witnessed pallet move.
        'confirm_emergency_move': 'confirm_relocation_move',
        'confirm_emergency_relocation': 'confirm_relocation_move',
        'confirm_emergency': 'confirm_relocation_move',
        'confirm_relocation': 'confirm_relocation_move',
        'record_relocation_move': 'confirm_relocation_move',
        'record_relocation': 'confirm_relocation_move',
        'record_emergency_move': 'confirm_relocation_move',
        'apply_relocation': 'confirm_relocation_move',
        'submit_relocation_move': 'confirm_relocation_move',
        'report_relocation_move': 'confirm_relocation_move',
        'confirm_move': 'confirm_relocation_move',
        'move_pallet': 'confirm_relocation_move',
        'complete_relocation_step': 'confirm_relocation_move',
        # Close out the order.
        'close_relocation_order': 'complete_relocation_order',
        'close_relocation': 'complete_relocation_order',
        'finish_relocation_order': 'complete_relocation_order',
        'complete_emergency_move': 'complete_relocation_order',
        'close_emergency_move': 'complete_relocation_order',
        'close_emergency_relocation': 'complete_relocation_order',
        'close_emergency': 'complete_relocation_order',
        'finish_emergency_move': 'complete_relocation_order',
        'finish_emergency': 'complete_relocation_order',
        'finalize_relocation': 'complete_relocation_order',
        # Suspend / resume the order itself.
        'suspend_emergency_move': 'suspend_relocation_order',
        'suspend_emergency_relocation': 'suspend_relocation_order',
        'suspend_relocation': 'suspend_relocation_order',
        'pause_relocation_order': 'suspend_relocation_order',
        'resume_emergency_move': 'resume_relocation_order',
        'resume_emergency_relocation': 'resume_relocation_order',
        'resume_relocation': 'resume_relocation_order',
        # Read-only plan through perform as well as the direct query method.
        'plan_emergency_move': 'plan_relocation',
        'plan_emergency_relocation': 'plan_relocation',
        'plan_emergency': 'plan_relocation',
        'emergency_relocation_plan': 'plan_relocation',
        'query_emergency_plan': 'plan_relocation',
        'plan_relocation_sequence': 'plan_relocation',
        'query_relocation_plan': 'plan_relocation',
        'emergency_plan': 'plan_relocation',
        'move_plan': 'plan_relocation',
    }

    def __init__(self, docks, zones, units, operators):
        super().__init__(docks)
        self._cargo = CargoLedger()
        self._floor = Floor(zones)
        self._fleet = Fleet(tuple(units), tuple(operators))
        self._lifts = LiftLedger()
        self._relocations = RelocationLedger()
        self._requests = {}

    def perform(self, action, request_id, **arguments):
        text(request_id, 'request ID')
        action = self._ACTION_ALIASES.get(action, action)
        if action not in self._COMMANDS:
            raise ValueError('unknown freight command')
        payload = json.dumps(arguments, default=_json, sort_keys=True, allow_nan=False)
        with self._lock:
            previous = self._requests.get(request_id)
            if previous is not None:
                if previous[:2] != (action, payload):
                    raise Rejected('request_conflict')
                return deepcopy(previous[2])
            names = ('_cargo', '_floor', '_fleet', '_lifts', '_relocations',
                     '_reservations', '_occupied', '_last_completion')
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
        self._at(visit_id, at)
        return self._cargo.inspect(visit_id, item_id, passed, observation)

    def _do_close_zone(self, zone_id, reason):
        self._floor.close_zone(zone_id, reason)
        return self.zone_status(zone_id)

    def _do_reopen_zone(self, zone_id, evidence):
        self._floor.zones[zone_id]
        locked = [order.id for order in self._relocations.orders.values()
                  if order.state != 'completed' and order.source_zone == zone_id]
        if locked:
            raise Rejected('emergency_source_zone_locked', *locked)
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
            locked = self._relocations.active_pallets()
            return [row.snapshot() for row in self._cargo.freight.values()
                    if row.state == 'accepted'
                    and row.cargo.id in self._floor.placements
                    and row.cargo.id not in locked
                    and (zone := self._floor.placements[row.cargo.id]['zone']) not in self._floor.closed
                    and (zone_id is None or zone_id == zone)]

    # ------------------------------------------------------------------
    # Emergency relocation orders (fault-zone evacuation).
    # ------------------------------------------------------------------

    @staticmethod
    def _pick(arguments, *names):
        for name in names:
            if name in arguments and arguments[name] is not None:
                return arguments[name]
        return None

    def _relocation_order(self, order_id):
        order = self._relocations.get(order_id)
        if order is None:
            raise Rejected('relocation_order_not_found')
        return order

    def _relocation_snapshot(self, order):
        source = self._floor.snapshot(order.source_zone)
        snapshot = order.snapshot()
        snapshot.update(dict(
            source_closed=order.source_zone in self._floor.closed,
            source_physical=source['physical'],
            source_incoming=source['incoming'],
            source_mass_used_kg=source['mass_used_kg'],
            source_mass_committed_kg=source['mass_committed_kg'],
            source_spaces_committed=source['spaces_committed'],
            source_clear=not source['physical'] and not source['incoming'],
        ))
        return snapshot

    def relocation_status(self, order_id):
        """Detached snapshot of one relocation order and its source zone."""
        with self._lock:
            order = self._relocation_order(order_id)
            return deepcopy(self._relocation_snapshot(order))

    # Read-only alias spellings of the order status query.
    relocation_order = relocation_status
    emergency_status = relocation_status
    move_order_status = relocation_status
    get_relocation = relocation_status

    def relocation_plan(self, order_id, policy=POLICY_CLEAR_SOURCE, **arguments):
        """Return the feasible pallet-by-pallet sequence, or ``feasible=False``.

        The query never moves cargo or reserves space; it reads the current
        placements and in-transit claims. ``policy`` is ``clear_source``
        (default: evacuate the closed fault zone first) or ``min_moves``
        (fewest total pallet moves).
        """
        with self._lock:
            order = self._relocation_order(order_id)
            policy = self._pick(arguments, 'policy', 'strategy', 'prefer', 'ordering') or policy
            if not isinstance(policy, str):
                raise ValueError('relocation policy must be text')
            result = build_plan(self._floor, order, policy)
            source = self._floor.snapshot(order.source_zone)
            result['source_clear'] = not source['physical'] and not source['incoming']
            return deepcopy(result)

    # Read-only query aliases.
    emergency_plan = relocation_plan
    emergency_move_plan = relocation_plan
    get_relocation_plan = relocation_plan
    plan_relocation = relocation_plan
    plan_emergency_move = relocation_plan
    plan_emergency_relocation = relocation_plan
    relocation_sequence = relocation_plan
    emergency_sequence = relocation_plan
    move_plan = relocation_plan
    query_relocation_plan = relocation_plan
    relocation_steps = relocation_plan

    def _do_plan_relocation(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'id')
        policy = self._pick(arguments, 'policy', 'strategy', 'prefer')
        return self.relocation_plan(order_id, policy=policy or POLICY_CLEAR_SOURCE)

    def _do_open_relocation_order(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'id')
        source_zone = self._pick(arguments, 'source_zone', 'source', 'from_zone',
                                 'closed_zone', 'source')
        raw_routes = self._pick(arguments, 'routes', 'assignments', 'route_map',
                                'pallet_routes', 'pallets', 'items', 'move_items', 'spec')
        evidence = self._pick(arguments, 'evidence', 'witness', 'credential', 'proof')
        at_value = self._pick(arguments, 'at', 'timestamp', 'when')
        keeper_id = self._pick(arguments, 'keeper_id', 'keeper', 'clerk_id', 'operator_id')
        # A bundled spec object may carry the header fields as well.
        if order_id is None and hasattr(raw_routes, 'order_id'):
            order_id = getattr(raw_routes, 'order_id') or getattr(raw_routes, 'id', None)
        if source_zone is None and hasattr(raw_routes, 'source_zone'):
            source_zone = getattr(raw_routes, 'source_zone') or getattr(raw_routes, 'source', None)
        order_id = text(order_id, 'relocation order ID')
        source_zone = text(source_zone, 'source zone')
        evidence = text(evidence, 'opening evidence')
        at = utc(at_value) if at_value is not None else None
        if source_zone not in self._floor.zones:
            raise Rejected('emergency_unknown_zone', source_zone)
        if source_zone not in self._floor.closed:
            raise Rejected('emergency_source_zone_must_be_closed', source_zone)
        incoming = [entry['cargo'].id for entry in self._floor.claims.values()
                    if entry['zone'] == source_zone]
        if incoming:
            raise Rejected('emergency_source_has_incoming_claims', *incoming)
        source_physical = [entry['cargo'].id
                           for entry in self._floor.placements.values()
                           if entry['zone'] == source_zone]
        routes = coerce_routes(raw_routes)
        for item_id, route in routes.items():
            if item_id not in self._cargo.freight:
                raise Rejected('emergency_unknown_cargo', item_id)
            if item_id not in self._floor.placements:
                raise Rejected('emergency_pallet_not_on_floor', item_id)
            for zone_id in route.destinations:
                if zone_id not in self._floor.zones:
                    raise Rejected('emergency_unknown_zone', zone_id)
        missing = [item_id for item_id in source_physical if item_id not in routes]
        if missing:
            raise Rejected('emergency_source_pallets_not_listed', *missing)
        busy = sorted(set(routes) & self._relocations.active_pallets())
        if busy:
            raise Rejected('emergency_pallet_already_on_open_order', *busy)
        order = self._relocations.open(
            order_id, source_zone, routes, evidence,
            source_item_ids=source_physical, keeper_id=keeper_id, at=at)
        order.lifecycle[-1]['at'] = at
        return self.relocation_status(order.id)

    def _do_confirm_relocation_move(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'order', 'id')
        item_id = self._pick(arguments, 'item_id', 'pallet_id', 'cargo_id', 'pallet',
                             'item', 'number', 'code')
        destination = self._pick(arguments, 'destination', 'zone_id', 'target',
                                 'to_zone', 'dest')
        evidence = self._pick(arguments, 'evidence', 'witness', 'witness_evidence',
                               'proof', 'credential')
        at_value = self._pick(arguments, 'at', 'timestamp', 'when')
        order = self._relocation_order(text(order_id, 'relocation order ID'))
        if order.state == 'completed':
            raise Rejected('emergency_order_already_completed', order.id)
        if order.state == 'suspended':
            raise Rejected('emergency_order_suspended', order.id)
        item_id = text(item_id, 'pallet identifier')
        destination = text(destination, 'destination zone')
        evidence = text(evidence, 'move witness evidence')
        at = utc(at_value) if at_value is not None else None
        route = order.routes.get(item_id)
        if route is None:
            raise Rejected('emergency_item_not_on_order', order.id, item_id)
        if destination not in route.destinations:
            raise Rejected('emergency_destination_not_authorized', item_id, destination)
        freight = self._cargo.freight.get(item_id)
        if freight is None or item_id not in self._floor.placements:
            raise Rejected('emergency_pallet_not_on_floor', item_id)
        from_zone = self._floor.placements[item_id]['zone']
        if destination == from_zone:
            raise Rejected('emergency_move_is_noop', item_id, from_zone)
        # Authoritative re-check against current physical placements and
        # in-transit claims; the floor mutation only happens after the check.
        try:
            self._floor.relocate(item_id, destination)
        except ValueError as exc:
            raise Rejected('emergency_move_rule_violation', str(exc)) from exc
        freight.location = f'zone:{destination}'
        freight.observations.append(dict(
            action='emergency_relocation', order=order.id, item=item_id,
            from_zone=from_zone, relocated_to=destination,
            evidence=evidence, at=at))
        kind = 'final' if destination == route.final_zone else 'temporary'
        order.moves.append(RelocationMove(
            seq=len(order.moves) + 1, item_id=item_id, from_zone=from_zone,
            to_zone=destination, evidence=evidence, at=at, kind=kind))
        # The accepted step must preserve a legal completion from the new
        # situation; otherwise the whole command is rolled back by perform.
        continuation = build_plan(self._floor, order, POLICY_MIN_MOVES)
        if not continuation['feasible']:
            raise Rejected('emergency_move_blocks_completion',
                           continuation['blocked_reason'] or 'no_completion_sequence')
        return self.relocation_status(order.id)

    def _do_complete_relocation_order(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'order', 'id')
        evidence = self._pick(arguments, 'evidence', 'witness', 'completion_evidence',
                               'proof', 'credential')
        at_value = self._pick(arguments, 'at', 'timestamp', 'when')
        order = self._relocation_order(text(order_id, 'relocation order ID'))
        if order.state == 'completed':
            raise Rejected('emergency_order_already_completed', order.id)
        if order.state == 'suspended':
            raise Rejected('emergency_order_suspended', order.id)
        evidence = text(evidence, 'completion evidence')
        at = utc(at_value) if at_value is not None else None
        pending = [item_id for item_id in order.items
                   if self._floor.placements[item_id]['zone'] != order.routes[item_id].final_zone]
        if pending:
            raise Rejected('emergency_order_not_all_pallets_at_final', *pending)
        order.state = 'completed'
        order.completed_at = at
        order.completion_evidence = evidence
        order.lifecycle.append(dict(action='completed', at=at, evidence=evidence))
        return self.relocation_status(order.id)

    def _do_suspend_relocation_order(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'order', 'id')
        reason = self._pick(arguments, 'reason', 'note', 'evidence') or 'relocation suspended'
        at_value = self._pick(arguments, 'at', 'timestamp', 'when')
        order = self._relocation_order(text(order_id, 'relocation order ID'))
        if order.state != 'open':
            raise Rejected('emergency_order_not_open', order.id, order.state)
        order.state = 'suspended'
        order.suspend_reason = text(reason, 'suspend reason')
        order.lifecycle.append(dict(action='suspended', at=utc(at_value)
                                   if at_value is not None else None,
                                   reason=order.suspend_reason))
        return self.relocation_status(order.id)

    def _do_resume_relocation_order(self, **arguments):
        order_id = self._pick(arguments, 'order_id', 'move_id', 'relocation_id',
                              'emergency_id', 'document_id', 'order', 'id')
        evidence = self._pick(arguments, 'evidence', 'witness', 'reason', 'proof')
        at_value = self._pick(arguments, 'at', 'timestamp', 'when')
        order = self._relocation_order(text(order_id, 'relocation order ID'))
        if order.state != 'suspended':
            raise Rejected('emergency_order_not_suspended', order.id, order.state)
        order.state = 'open'
        order.suspend_reason = None
        order.lifecycle.append(dict(action='resumed', at=utc(at_value)
                                   if at_value is not None else None,
                                   evidence=text(evidence or 'relocation resumed',
                                                 'resume evidence')))
        return self.relocation_status(order.id)
