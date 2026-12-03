"""Numbered freight and the difference between declaration and physical custody."""

from dataclasses import asdict, dataclass, field

from .tally import Tally, TallyGroup, effective_candidates


def text(value, name='identifier'):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be nonempty text')
    return value


def positive(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f'{name} must be a positive integer')
    return value


@dataclass(frozen=True)
class Cargo:
    id: str
    mass_kg: int
    position_mm: int
    hazard: str = 'general'
    pallet_spaces: int = 1

    def __post_init__(self):
        text(self.id)
        positive(self.mass_kg, 'cargo mass')
        positive(self.pallet_spaces, 'pallet spaces')
        if type(self.position_mm) is not int or self.position_mm < 0:
            raise ValueError('cargo position must be a nonnegative integer')
        if self.hazard not in ('general', 'flammable', 'oxidizer'):
            raise ValueError('unknown cargo hazard')


@dataclass
class Freight:
    cargo: Cargo
    visit_id: str
    state: str = 'declared'
    location: str = 'vehicle'
    scan_evidence: str | None = None
    condition: str | None = None
    observations: list = field(default_factory=list)

    def snapshot(self):
        return asdict(self)


@dataclass
class Visit:
    id: str
    reservation_id: str
    vehicle_id: str
    driver_id: str
    expected_seal: str
    observed_seal: str
    cargo_ids: tuple[str, ...]
    profile: object
    state: str = 'working'
    discrepancies: dict = field(default_factory=dict)
    handovers: list = field(default_factory=list)
    bay_clear: dict | None = None
    last_action: object = None


class CargoLedger:
    def __init__(self):
        self.visits = {}
        self.freight = {}
        self.pallets = {}
        self.groups = {}

    def visit(self, key, working=True):
        visit = self.visits[key]
        if working and visit.state != 'working':
            raise ValueError('visit is not open for cargo operations')
        return visit

    def item(self, visit_id, item_id):
        freight = self.freight[item_id]
        if freight.visit_id != visit_id:
            raise ValueError('cargo belongs to another vehicle visit')
        return freight

    def scan(self, visit_id, item_id, evidence):
        self.visit(visit_id)
        freight = self.item(visit_id, item_id)
        if freight.state != 'declared':
            raise ValueError('cargo has already been counted or disposed')
        freight.state = 'on_vehicle'
        freight.scan_evidence = text(evidence, 'physical scan evidence')
        return freight.snapshot()

    def shortage(self, visit_id, item_id, evidence):
        visit = self.visit(visit_id)
        freight = self.item(visit_id, item_id)
        if freight.state != 'declared':
            raise ValueError('physically observed cargo cannot be declared absent')
        freight.state = 'shortage'
        freight.location = 'not_observed'
        visit.discrepancies[f'shortage:{item_id}'] = dict(
            kind='shortage', item=item_id, evidence=text(evidence), acknowledgement=None)
        return freight.snapshot()

    def inspect(self, visit_id, item_id, passed, observation):
        visit = self.visit(visit_id)
        freight = self.item(visit_id, item_id)
        if freight.state not in ('on_floor', 'quarantined', 'accepted'):
            raise ValueError('cargo inspection requires landed physical custody')
        if type(passed) is not bool:
            raise ValueError('inspection must have a boolean outcome')
        freight.condition = 'accepted' if passed else 'held'
        freight.state = 'accepted' if passed else 'quarantined'
        freight.observations.append(dict(passed=passed, observation=text(observation)))
        if not passed:
            visit.discrepancies[f'quality:{item_id}'] = dict(
                kind='quality', item=item_id, evidence=observation, acknowledgement=None)
        return freight.snapshot()

    def retain(self, visit_id, item_id, reason):
        visit = self.visit(visit_id)
        freight = self.item(visit_id, item_id)
        if freight.state != 'on_vehicle':
            raise ValueError('retained freight must be physically on this vehicle')
        freight.state = 'retained'
        visit.discrepancies[f'retained:{item_id}'] = dict(
            kind='retained', item=item_id, evidence=text(reason), acknowledgement=None)
        return freight.snapshot()

    def receive_group(self, visit_id, group_id, witness, pallets, at):
        """Count physically present pallets whose labels await identification."""
        visit = self.visit(visit_id)
        if group_id in self.groups:
            raise ValueError('tally group ID already exists')
        if any(group.visit_id == visit_id and not group.fully_resolved()
               for group in self.groups.values()):
            raise ValueError('vehicle already has an unresolved tally group')
        witness = text(witness, 'tally witness')
        if witness == visit.driver_id:
            raise ValueError('driver cannot witness their own cargo tally')
        if not isinstance(pallets, (list, tuple)) or not pallets:
            raise ValueError('tally group requires physical pallets')
        entries = {}
        for entry in pallets:
            if not isinstance(entry, dict):
                raise ValueError('tally pallet entries must be mappings')
            temp = text(entry.get('pallet'), 'temporary pallet ID')
            position = entry.get('position_mm')
            if type(position) is not int or not 0 <= position <= visit.profile.length_mm:
                raise ValueError('pallet position must be integer millimetres on the deck')
            candidates = entry.get('candidates')
            if not isinstance(candidates, (list, tuple)) or not candidates:
                raise ValueError('tally candidates must be a nonempty list')
            candidates = tuple(dict.fromkeys(text(item, 'manifest cargo ID')
                                             for item in candidates))
            if temp in entries or temp in self.pallets or temp in self.freight:
                raise ValueError('temporary pallet ID is already registered')
            entries[temp] = (position, candidates)
        manifests = []
        for position, candidates in entries.values():
            for manifest in candidates:
                freight = self.freight.get(manifest)
                if freight is None or freight.visit_id != visit_id:
                    raise ValueError('tally candidate is not manifest cargo of this visit')
                if freight.state != 'declared':
                    raise ValueError('tally candidate is already physically accounted for')
                if freight.cargo.hazard != 'general' or freight.cargo.pallet_spaces != 1:
                    raise ValueError('tally supports only general single-pallet cargo')
                manifests.append(manifest)
        if len(set(manifests)) != len(entries):
            raise ValueError('tally group must match its manifest lines one-to-one')
        candidates = {temp: frozenset(options)
                      for temp, (position, options) in entries.items()}
        effective, matchings = effective_candidates(candidates)
        if not matchings:
            raise ValueError('tally group has no one-to-one correspondence')
        group = TallyGroup(group_id, visit_id, witness, effective, at)
        self.groups[group_id] = group
        for temp, (position, options) in entries.items():
            self.pallets[temp] = Tally(temp, visit_id, group_id, position)
        for manifest in set(manifests):
            freight = self.freight[manifest]
            freight.state = 'tallied'
            freight.location = f'group:{group_id}'
        return group

    def narrow_group(self, visit_id, group_id, restrictions, evidence, at):
        """Apply later identification evidence; it can only shrink possibilities."""
        self.visit(visit_id)
        group = self.groups[group_id]
        if group.visit_id != visit_id:
            raise ValueError('tally group belongs to another vehicle visit')
        evidence = text(evidence, 'identification evidence')
        if not isinstance(restrictions, (list, tuple)) or not restrictions:
            raise ValueError('identification requires restrictions')
        updated = dict(group.candidates)
        shrunk = False
        for entry in restrictions:
            if not isinstance(entry, dict):
                raise ValueError('identification entries must be mappings')
            temp = entry.get('pallet')
            if temp not in updated:
                raise ValueError('pallet is not part of this tally group')
            candidates = entry.get('candidates')
            if not isinstance(candidates, (list, tuple)) or not candidates:
                raise ValueError('identification candidates must be nonempty')
            candidates = frozenset(text(item, 'manifest cargo ID') for item in candidates)
            if not candidates <= updated[temp]:
                raise ValueError('identification can only narrow remaining possibilities')
            if candidates < updated[temp]:
                shrunk = True
            updated[temp] = candidates
        effective, matchings = effective_candidates(updated)
        if not matchings:
            raise ValueError('identification breaks the one-to-one correspondence')
        if not shrunk:
            raise ValueError('identification does not narrow any possibility')
        group.candidates = effective
        group.evidence.append(dict(
            at=at, evidence=evidence,
            restrictions=[dict(pallet=entry['pallet'],
                               candidates=sorted(entry['candidates']))
                          for entry in restrictions]))
        return group
