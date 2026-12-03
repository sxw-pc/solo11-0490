"""Emergency relocation orders for physical pallets left by departed vehicles.

A relocation order is the keeper's witnessed, multi-pallet rearrangement
anchored on an already closed source zone (the fault zone awaiting repair).
Every participating pallet keeps exactly one designated final zone and an
optional set of zones where it may be temporarily rested.

The planner is read-only: it searches the current physical placements together
with the in-transit claims counted by ``storage.Floor`` and returns an ordered
list of whole-pallet moves that can be confirmed one by one. A confirmation is
re-checked against the live floor and must leave a state from which a legal
completion sequence still exists.
"""

from dataclasses import asdict, dataclass, field, is_dataclass

from .cargo import text

POLICY_CLEAR_SOURCE = 'clear_source'
POLICY_MIN_MOVES = 'min_moves'
POLICIES = (POLICY_CLEAR_SOURCE, POLICY_MIN_MOVES)

# Stable rejection codes used by the terminal layer.
ERR_ORDER_NOT_FOUND = 'relocation_order_not_found'
ERR_SOURCE_NOT_CLOSED = 'emergency_source_zone_must_be_closed'
ERR_SOURCE_CLAIMS = 'emergency_source_has_incoming_claims'
ERR_SOURCE_PALLETS_MISSING = 'emergency_source_pallets_not_listed'
ERR_UNKNOWN_CARGO = 'emergency_unknown_cargo'
ERR_CARGO_NOT_FLOOR = 'emergency_pallet_not_on_floor'
ERR_UNKNOWN_ZONE = 'emergency_unknown_zone'
ERR_PALLET_BUSY = 'emergency_pallet_already_on_open_order'
ERR_DUPLICATE_ORDER = 'relocation_order_exists'
ERR_ITEM_NOT_ON_ORDER = 'emergency_item_not_on_order'
ERR_DEST_NOT_AUTHORIZED = 'emergency_destination_not_authorized'
ERR_NOOP = 'emergency_move_is_noop'
ERR_ORDER_COMPLETED = 'emergency_order_already_completed'
ERR_ORDER_SUSPENDED = 'emergency_order_suspended'
ERR_NOT_ALL_PLACED = 'emergency_order_not_all_pallets_at_final'
ERR_BLOCKS_COMPLETION = 'emergency_move_blocks_completion'
ERR_SOURCE_LOCKED = 'emergency_source_zone_locked'


@dataclass(frozen=True)
class Route:
    """One pallet's designated final zone and permitted temporary zones."""

    final_zone: str
    temp_zones: tuple[str, ...] = ()

    def __post_init__(self):
        text(self.final_zone, 'final zone')
        temps = tuple(text(zone, 'temporary zone') for zone in self.temp_zones)
        if len(set(temps)) != len(temps):
            raise ValueError('duplicate temporary zones in route')
        if self.final_zone in temps:
            raise ValueError('final zone cannot also be a temporary zone')
        object.__setattr__(self, 'temp_zones', temps)

    @property
    def destinations(self):
        """All zones this pallet may legally be landed in, route order."""
        return self.temp_zones + (self.final_zone,)

    def snapshot(self):
        return dict(final_zone=self.final_zone, temporary_zones=list(self.temp_zones))


@dataclass
class RelocationMove:
    seq: int
    item_id: str
    from_zone: str
    to_zone: str
    evidence: str
    at: object = None
    kind: str = 'temporary'  # 'temporary' or 'final'


@dataclass
class RelocationOrder:
    id: str
    source_zone: str
    routes: dict[str, Route]
    evidence: str
    source_item_ids: tuple[str, ...] = ()
    keeper_id: str | None = None
    opened_at: object = None
    state: str = 'open'  # 'open' | 'suspended' | 'completed'
    moves: list[RelocationMove] = field(default_factory=list)
    lifecycle: list[dict] = field(default_factory=list)
    suspend_reason: str | None = None
    completed_at: object = None
    completion_evidence: str | None = None

    @property
    def items(self):
        return tuple(self.routes.keys())

    def snapshot(self):
        return dict(
            id=self.id,
            source_zone=self.source_zone,
            source_item_ids=list(self.source_item_ids),
            state=self.state,
            keeper_id=self.keeper_id,
            opened_at=self.opened_at,
            evidence=self.evidence,
            routes={item_id: route.snapshot()
                    for item_id, route in self.routes.items()},
            items=list(self.items),
            moves=[asdict(move) for move in self.moves],
            move_count=len(self.moves),
            lifecycle=list(self.lifecycle),
            suspend_reason=self.suspend_reason,
            completed_at=self.completed_at,
            completion_evidence=self.completion_evidence,
        )


class RelocationLedger:
    """Unresolved relocation orders; the terminal owns the floor/cargo ledgers."""

    def __init__(self):
        self.orders: dict[str, RelocationOrder] = {}

    def open(self, order_id, source_zone, routes, evidence,
             source_item_ids=(), keeper_id=None, at=None):
        order_id = text(order_id, 'relocation order ID')
        if order_id in self.orders:
            raise ValueError(ERR_DUPLICATE_ORDER)
        order = RelocationOrder(
            id=order_id,
            source_zone=source_zone,
            routes=routes,
            evidence=text(evidence, 'opening evidence'),
            source_item_ids=tuple(source_item_ids),
            keeper_id=keeper_id,
            opened_at=at,
        )
        order.lifecycle.append(dict(action='opened', at=at, evidence=order.evidence,
                                   source_zone=source_zone))
        self.orders[order_id] = order
        return order

    def get(self, order_id):
        return self.orders.get(text(order_id, 'relocation order ID'))

    def active_pallets(self):
        """Pallets attached to an order that has not been closed out."""
        return {item_id for order in self.orders.values()
                if order.state != 'completed' for item_id in order.routes}


# ---------------------------------------------------------------------------
# Input coercion: the public perform entry accepts the route specification in
# several conventional shapes and keyword spellings.
# ---------------------------------------------------------------------------

_ITEM_KEYS = ('item_id', 'pallet_id', 'cargo_id', 'pallet', 'item', 'number', 'id', 'code')
_FINAL_KEYS = ('final_zone', 'final', 'destination', 'target', 'finalLocation', 'final_destination', 'final_location')
_TEMP_KEYS = ('temporary_zones', 'temporary', 'temp_zones', 'temps',
              'allowed_temporary', 'allowed_temporary_zones', 'allowed_zones',
              'rest_zones', 'temp', 'via')


def _first(mapping, keys):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _attr_first(obj, keys):
    for key in keys:
        value = getattr(obj, key, None)
        if value is not None:
            return value
    return None


def _as_zone_list(value):
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        result = []
        for zone in value:
            zone = getattr(zone, 'id', zone)
            result.append(text(zone, 'temporary zone'))
        return tuple(result)
    return (text(getattr(value, 'id', value), 'temporary zone'),)


def coerce_route(value):
    """Coerce one pallet route value into a ``Route``."""
    if isinstance(value, Route):
        return value
    if not isinstance(value, (dict, list, tuple, str)) and hasattr(value, '__dict__'):
        final = _attr_first(value, _FINAL_KEYS)
        temps = _attr_first(value, _TEMP_KEYS)
        if final is not None:
            return Route(text(getattr(final, 'id', final), 'final zone'),
                         _as_zone_list(temps))
    if isinstance(value, dict):
        final = _first(value, _FINAL_KEYS)
        if final is None:
            # Also accept {'zone': X, 'via': [...]} style.
            final = value.get('zone') or value.get('to_zone')
        temps = _first(value, _TEMP_KEYS)
        return Route(text(getattr(final, 'id', final), 'final zone'),
                     _as_zone_list(temps))
    if isinstance(value, (list, tuple)):
        if not value:
            raise ValueError('route requires a final zone')
        final = value[0]
        temps = value[1] if len(value) > 1 else ()
        return Route(text(getattr(final, 'id', final), 'final zone'),
                     _as_zone_list(temps))
    return Route(text(getattr(value, 'id', value), 'final zone'), ())


def coerce_routes(raw):
    """Coerce the opening route specification into ``{item_id: Route}``.

    Accepts the canonical ``{item: {'final_zone': ..., 'temporary_zones': [...]}}``
    mapping, a list of route dictionaries/dataclasses carrying the pallet id,
    and a spec object exposing ``routes``/``assignments``/``pallets``.
    """
    if raw is None:
        raise ValueError('relocation routes are required')
    # Unwrap a single spec/order object that bundles the route collection.
    if not isinstance(raw, (dict, list, tuple, set, frozenset, Route)) and hasattr(raw, '__dict__'):
        for attr in ('routes', 'assignments', 'route_map', 'pallet_routes', 'pallets', 'items'):
            inner = getattr(raw, attr, None)
            if inner is not None:
                raw = inner
                break
    routes: dict[str, Route] = {}
    if isinstance(raw, dict):
        # A mapping may itself be the {item: route} form, or a single route
        # description carrying an item key.
        for key, value in raw.items():
            if isinstance(value, (dict, Route, list, tuple)) or hasattr(value, 'final_zone'):
                item_id = key if not isinstance(key, int) else _first(raw, _ITEM_KEYS)
                route = coerce_route(value)
                routes[text(item_id, 'pallet ID')] = route
            else:
                raise ValueError('unrecognized relocation route specification')
    elif isinstance(raw, (list, tuple, set, frozenset)):
        for entry in raw:
            if isinstance(entry, dict):
                item_id = _first(entry, _ITEM_KEYS)
                if item_id is None:
                    raise ValueError('route entry requires a pallet identifier')
                route = coerce_route(entry)
            elif isinstance(entry, (list, tuple)):
                # (item_id, final_zone) or (item_id, final_zone, temp_zones).
                if len(entry) < 2:
                    raise ValueError('route tuple requires pallet id and final zone')
                item_id, final = entry[0], entry[1]
                temps = entry[2] if len(entry) > 2 else ()
                route = Route(text(getattr(final, 'id', final), 'final zone'),
                              _as_zone_list(temps))
            elif isinstance(entry, Route):
                raise ValueError('Route list entries must include the pallet id')
            elif hasattr(entry, '__dict__') or is_dataclass(entry):
                item_id = _attr_first(entry, _ITEM_KEYS)
                final = _attr_first(entry, _FINAL_KEYS)
                temps = _attr_first(entry, _TEMP_KEYS)
                if item_id is None or final is None:
                    raise ValueError('route entry requires pallet id and final zone')
                route = Route(text(getattr(final, 'id', final), 'final zone'),
                              _as_zone_list(temps))
            else:
                raise ValueError('unrecognized relocation route entry')
            item_id = text(getattr(item_id, 'id', item_id), 'pallet ID')
            if item_id in routes:
                raise ValueError(f'duplicate route for pallet {item_id}')
            routes[item_id] = route
    else:
        raise ValueError('relocation routes must be a mapping or a list')
    if not routes:
        raise ValueError('relocation order requires at least one pallet route')
    return routes


# ---------------------------------------------------------------------------
# Read-only planner over the live Floor state.
# ---------------------------------------------------------------------------

def _destination_ok(floor, positions, cargo, destination):
    """Mirror ``Floor._check`` using simulated participant positions.

    ``positions`` maps every order pallet to its simulated zone; all other
    placements and every in-transit claim stay exactly as recorded.
    Returns ``(ok, reason_code)``.
    """
    zone = floor.zones[destination]
    if destination in floor.closed:
        return False, 'storage_zone_closed'
    if cargo.hazard not in zone.hazards:
        return False, 'hazard_not_permitted_in_zone'
    loads = []
    for cargo_id, entry in floor.placements.items():
        zone_id = positions.get(cargo_id, entry['zone'])
        if zone_id == destination:
            loads.append(entry['cargo'])
    for entry in floor.claims.values():
        if entry['zone'] == destination:
            loads.append(entry['cargo'])
    if sum(item.mass_kg for item in loads) + cargo.mass_kg > zone.mass_limit_kg:
        return False, 'storage_mass_capacity_exceeded'
    if sum(item.pallet_spaces for item in loads) + cargo.pallet_spaces > zone.pallet_spaces:
        return False, 'storage_pallet_capacity_exceeded'
    hazards = {item.hazard for item in loads} | {cargo.hazard}
    if {'flammable', 'oxidizer'} <= hazards:
        return False, 'incompatible_hazards_share_zone'
    return True, None


def _initial_positions(floor, order):
    missing = [item_id for item_id in order.items if item_id not in floor.placements]
    if missing:
        raise ValueError(f'order pallets are not all on the floor: {missing}')
    return {item_id: floor.placements[item_id]['zone'] for item_id in order.items}


def _transitions(floor, order, positions):
    """Yield ``(item_id, from_zone, to_zone, reason_if_blocked)`` candidates.

    Business stage rule: a pallet at its opening/current non-route position may
    go straight to its final or to one permitted temporary zone; once it sits
    in a permitted temporary zone its only onward destination is its final.
    """
    for item_id in order.items:
        cargo = floor.placements[item_id]['cargo']
        route = order.routes[item_id]
        current = positions[item_id]
        if current == route.final_zone:
            continue
        if current in route.temp_zones:
            destinations = (route.final_zone,)
        else:
            destinations = route.temp_zones + (route.final_zone,)
        for destination in destinations:
            if destination == current:
                continue
            ok, reason = _destination_ok(floor, positions, cargo, destination)
            yield item_id, current, destination, ok, reason


def _key(order, positions):
    return tuple(positions[item_id] for item_id in order.items)


def _positions_from_key(order, key):
    return {item_id: zone for item_id, zone in zip(order.items, key)}


def bfs_path(floor, order, positions=None):
    """Return a shortest complete step list (list of dicts) or ``None``."""
    if positions is None:
        positions = _initial_positions(floor, order)
    items = order.items
    start_key = _key(order, positions)
    goal_key = tuple(order.routes[item].final_zone for item in items)
    if start_key == goal_key:
        return []
    parents = {start_key: None}
    edge = {}
    queue = [start_key]
    head = 0
    while head < len(queue):
        key = queue[head]
        head += 1
        current_positions = _positions_from_key(order, key)
        for item_id, from_zone, to_zone, ok, _reason in _transitions(
                floor, order, current_positions):
            if not ok:
                continue
            new_positions = dict(current_positions)
            new_positions[item_id] = to_zone
            new_key = _key(order, new_positions)
            if new_key in parents:
                continue
            parents[new_key] = key
            edge[new_key] = dict(item_id=item_id, from_zone=from_zone, to_zone=to_zone)
            if new_key == goal_key:
                steps = []
                walk = new_key
                while parents[walk] is not None:
                    step = dict(edge[walk])
                    step['kind'] = ('final'
                                    if step['to_zone'] == order.routes[step['item_id']].final_zone
                                    else 'temporary')
                    steps.append(step)
                    walk = parents[walk]
                steps.reverse()
                for seq, step in enumerate(steps, 1):
                    step['seq'] = seq
                return steps
            queue.append(new_key)
    return None


def _source_clear_step(order, steps):
    """1-based step at which every source-origin pallet has left the source."""
    source_items = tuple(order.source_item_ids)
    if not source_items or not steps:
        return None
    positions = {item_id: order.source_zone for item_id in source_items}
    cleared_at = None
    for index, step in enumerate(steps, 1):
        if step['item_id'] in positions and step['from_zone'] == order.source_zone:
            positions[step['item_id']] = step['to_zone']
        if all(zone != order.source_zone for zone in positions.values()):
            cleared_at = index
            break
    return cleared_at


def greedy_plan(floor, order, policy):
    """Build a recommended walk by choosing, at each state, the best move that
    still admits a completion sequence.

    ``clear_source`` evacuates the anchored source zone first; ``min_moves``
    prefers the move with the shortest remaining completion.
    """
    positions = _initial_positions(floor, order)
    steps = []
    max_steps = 2 * len(order.items) + 4
    while _key(order, positions) != tuple(
            order.routes[item].final_zone for item in order.items):
        if len(steps) >= max_steps:
            return None
        candidates = []
        for item_id, from_zone, to_zone, ok, reason in _transitions(
                floor, order, positions):
            if not ok:
                continue
            trial = dict(positions)
            trial[item_id] = to_zone
            if bfs_path(floor, order, trial) is None:
                continue
            route = order.routes[item_id]
            remaining = len(bfs_path(floor, order, trial))
            candidates.append(dict(item_id=item_id, from_zone=from_zone,
                                    to_zone=to_zone,
                                    kind='final' if to_zone == route.final_zone else 'temporary',
                                    remaining=remaining))
        if not candidates:
            return None
        if policy == POLICY_MIN_MOVES:
            candidates.sort(key=lambda s: (s['remaining'], s['item_id'],
                                          s['to_zone']))
        else:
            candidates.sort(key=lambda s: (
                0 if s['from_zone'] == order.source_zone else 1,
                0 if s['kind'] == 'final' else 1,
                s['remaining'], s['item_id'], s['to_zone']))
        chosen = candidates[0]
        steps.append(dict(seq=len(steps) + 1, **{k: chosen[k] for k in
                         ('item_id', 'from_zone', 'to_zone', 'kind')}))
        positions[chosen['item_id']] = chosen['to_zone']
    return steps


def _public_step(step):
    """Step snapshot with the canonical keys plus common spelling aliases."""
    return dict(step, pallet_id=step['item_id'], cargo_id=step['item_id'],
                destination=step['to_zone'], target=step['to_zone'],
                source=step['from_zone'], origin=step['from_zone'])


def _public_step_list(steps):
    return [_public_step(step) for step in steps]


def build_plan(floor, order, policy=POLICY_CLEAR_SOURCE):
    """Public read-only plan result for one order against live floor state."""
    if policy not in POLICIES:
        raise ValueError(f'unknown relocation policy: {policy}')
    shortest = bfs_path(floor, order)
    if shortest is None:
        positions = _initial_positions(floor, order)
        candidates = list(_transitions(floor, order, positions))
        diagnostics = [dict(item_id=item_id, pallet_id=item_id,
                            from_zone=from_zone, to_zone=to_zone,
                            destination=to_zone, reason=reason)
                       for item_id, from_zone, to_zone, ok, reason in candidates if not ok]
        reason = ('no_legal_next_move'
                  if not any(ok for *_, ok, _reason in candidates)
                  else 'no_completion_sequence')
        return dict(order_id=order.id, feasible=False, policy=policy,
                    source_zone=order.source_zone, steps=[], sequence=[],
                    step_count=0, source_clear_step=None, shortest=None,
                    blocked_reason=reason, blocked=diagnostics)
    if policy == POLICY_MIN_MOVES:
        recommended = shortest
    else:
        recommended = greedy_plan(floor, order, POLICY_CLEAR_SOURCE) or shortest
    alternative = shortest if policy == POLICY_CLEAR_SOURCE else greedy_plan(
        floor, order, POLICY_CLEAR_SOURCE)
    recommended_public = _public_step_list(recommended)
    shortest_public = _public_step_list(shortest)
    alternative_public = _public_step_list(alternative or [])
    return dict(
        order_id=order.id,
        feasible=True,
        policy=policy,
        source_zone=order.source_zone,
        steps=recommended_public,
        sequence=recommended_public,
        step_count=len(recommended),
        source_clear_step=_source_clear_step(order, recommended),
        shortest=dict(steps=shortest_public, sequence=shortest_public,
                      step_count=len(shortest),
                      source_clear_step=_source_clear_step(order, shortest)),
        alternative=dict(policy=POLICY_CLEAR_SOURCE if policy == POLICY_MIN_MOVES
                         else POLICY_MIN_MOVES,
                         steps=alternative_public, sequence=alternative_public,
                         step_count=len(alternative or []),
                         source_clear_step=_source_clear_step(order, alternative or [])),
        blocked_reason=None,
        blocked=[],
    )
