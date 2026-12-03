"""Physical floor occupancy, including unaccepted and quarantined freight."""

from dataclasses import asdict, dataclass

from .cargo import positive, text


@dataclass(frozen=True)
class Zone:
    id: str
    mass_limit_kg: int
    pallet_spaces: int
    hazards: frozenset[str] = frozenset({'general'})

    def __post_init__(self):
        text(self.id)
        positive(self.mass_limit_kg, 'zone mass limit')
        positive(self.pallet_spaces, 'zone pallet spaces')
        hazards = frozenset(self.hazards)
        if not hazards or not hazards <= {'general', 'flammable', 'oxidizer'}:
            raise ValueError('invalid permitted zone hazards')
        object.__setattr__(self, 'hazards', hazards)


class Floor:
    def __init__(self, zones):
        self.zones = {}
        self.placements = {}
        self.claims = {}
        self.closed = {}
        self.groups = {}
        for zone in zones:
            if zone.id in self.zones:
                raise ValueError('duplicate storage zone')
            self.zones[zone.id] = zone

    def set_group(self, group_id, assignments):
        """Record the remaining per-correspondence pallet masses of a tally group."""
        assignments = tuple(dict(assignment) for assignment in assignments)
        if assignments and assignments[0]:
            self.groups[group_id] = assignments
        else:
            self.groups.pop(group_id, None)

    def resolve_pallet(self, group_id, temp_id, cargo):
        """Fix an identified pallet to its manifest cargo, in flight or landed."""
        for key, entry in list(self.placements.items()):
            if entry['pallet'] == temp_id:
                del self.placements[key]
                entry.update(cargo=cargo, group=None, pallet=None)
                self.placements[cargo.id] = entry
        for entry in self.claims.values():
            if entry['pallet'] == temp_id:
                entry.update(cargo=cargo, group=None, pallet=None)
        assignments = self.groups.get(group_id)
        if assignments is not None:
            remaining = tuple({temp: mass for temp, mass in assignment.items()
                               if temp != temp_id}
                              for assignment in assignments)
            if remaining and remaining[0]:
                self.groups[group_id] = remaining
            else:
                del self.groups[group_id]

    def _entries(self, zone_id, ignore_placement=None, ignore_claim=None):
        entries = []
        for key, entry in self.placements.items():
            if key != ignore_placement and entry['zone'] == zone_id:
                entries.append(entry)
        for key, entry in self.claims.items():
            if key != ignore_claim and entry['zone'] == zone_id:
                entries.append(entry)
        return entries

    def _totals(self, entries):
        """(low, high, certain) mass; grouped pallets are joint per correspondence."""
        grouped = {}
        definite = 0
        for entry in entries:
            if entry['group'] is None:
                definite += entry['cargo'].mass_kg
            else:
                grouped.setdefault(entry['group'], set()).add(entry['pallet'])
        low = high = certain = definite
        for group_id, temps in grouped.items():
            totals = [sum(assignment[temp] for temp in temps)
                      for assignment in self.groups[group_id]]
            low += min(totals)
            high += max(totals)
            if min(totals) == max(totals):
                certain += min(totals)
        return low, high, certain

    def _check(self, zone_id, cargo, group=None, pallet=None,
               ignore_placement=None, ignore_claim=None):
        zone = self.zones[zone_id]
        if zone_id in self.closed:
            raise ValueError('storage zone is closed')
        if cargo.hazard not in zone.hazards:
            raise ValueError('cargo hazard is not permitted in the zone')
        entries = self._entries(zone_id, ignore_placement, ignore_claim)
        prospective = dict(zone=zone_id, cargo=cargo, group=group, pallet=pallet)
        low, high, _ = self._totals(entries + [prospective])
        if high > zone.mass_limit_kg:
            if low > zone.mass_limit_kg:
                raise ValueError('storage mass capacity exceeded')
            raise ValueError('storage mass capacity depends on unresolved cargo identity')
        spaces = sum(entry['cargo'].pallet_spaces for entry in entries) + cargo.pallet_spaces
        if spaces > zone.pallet_spaces:
            raise ValueError('storage pallet capacity exceeded')
        hazards = {entry['cargo'].hazard for entry in entries} | {cargo.hazard}
        if {'flammable', 'oxidizer'} <= hazards:
            raise ValueError('incompatible freight would share a storage zone')

    def claim(self, movement_id, zone_id, cargo, group=None, pallet=None):
        if movement_id in self.claims or cargo.id in self.placements:
            raise ValueError('cargo already has a floor allocation')
        if any(entry['cargo'].id == cargo.id for entry in self.claims.values()):
            raise ValueError('cargo already has an active destination claim')
        self._check(zone_id, cargo, group=group, pallet=pallet)
        self.claims[movement_id] = dict(zone=zone_id, cargo=cargo, group=group, pallet=pallet)

    def land(self, movement_id):
        entry = self.claims[movement_id]
        # A closure after lifting does not erase the cargo or silently admit it.
        self._check(entry['zone'], entry['cargo'], group=entry['group'],
                    pallet=entry['pallet'], ignore_claim=movement_id)
        del self.claims[movement_id]
        self.placements[entry['cargo'].id] = entry
        return entry['zone']

    def release_claim(self, movement_id):
        del self.claims[movement_id]

    def relocate(self, cargo_id, zone_id):
        entry = self.placements[cargo_id]
        self._check(zone_id, entry['cargo'], group=entry['group'],
                    pallet=entry['pallet'], ignore_placement=cargo_id)
        entry['zone'] = zone_id

    def close_zone(self, zone_id, reason):
        self.zones[zone_id]
        self.closed[zone_id] = text(reason)

    def reopen_zone(self, zone_id, evidence):
        self.zones[zone_id]
        text(evidence)
        self.closed.pop(zone_id, None)

    def snapshot(self, zone_id):
        zone = self.zones[zone_id]
        physical = [entry for entry in self.placements.values() if entry['zone'] == zone_id]
        pending = [entry for entry in self.claims.values() if entry['zone'] == zone_id]
        _, used, confirmed = self._totals(physical)
        _, committed, _ = self._totals(physical + pending)
        return dict(zone=asdict(zone) | {'hazards': sorted(zone.hazards)},
                    closed=self.closed.get(zone_id),
                    physical=[entry['cargo'].id for entry in physical],
                    incoming=[entry['cargo'].id for entry in pending],
                    mass_used_kg=used,
                    mass_confirmed_kg=confirmed,
                    mass_committed_kg=committed,
                    spaces_committed=sum(entry['cargo'].pallet_spaces
                                         for entry in physical + pending))
