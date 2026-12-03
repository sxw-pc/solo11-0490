"""Numbered freight and the difference between declaration and physical custody."""

from dataclasses import asdict, dataclass, field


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
    # Witnessed early departure evidence. Present only when the vehicle left before
    # the handover was signed. Its `cargo` mapping freezes the per-item destinations
    # seen at actual departure; `relocations` is the append-only witnessed custody
    # chain (cargo id, origin, destination, witness) recorded after that departure.
    early_release: dict | None = None


class CargoLedger:
    def __init__(self):
        self.visits = {}
        self.freight = {}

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

    def inspect(self, visit, item_id, passed, observation):
        freight = self.item(visit.id, item_id)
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
