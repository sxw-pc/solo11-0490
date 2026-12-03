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
    bound_position_mm: int | None = None

    @property
    def effective_position_mm(self):
        """The deck coordinate the vehicle reactions must use."""
        return self.cargo.position_mm if self.bound_position_mm is None else self.bound_position_mm

    def snapshot(self):
        result = asdict(self)
        result['effective_position_mm'] = self.effective_position_mm
        return result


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

    def lift_to_transfer(self, visit_id, item_id, transfer_id, target_position_mm):
        """Take a numbered pallet off its vehicle without a floor destination."""
        self.visit(visit_id)
        freight = self.item(visit_id, item_id)
        if freight.state != 'on_vehicle':
            raise ValueError('only freight physically on this vehicle can be transferred')
        freight.state = 'in_transfer'
        freight.location = f'transfer:{transfer_id}'
        freight.bound_position_mm = target_position_mm
        return freight

    def land_transfer(self, transfer, target_visit_id):
        """Book the pallet on the receiving deck at its confirmed position."""
        target = self.visit(target_visit_id)
        source = self.visits[transfer.source_visit_id]
        freight = self.item(transfer.source_visit_id, transfer.item_id)
        if freight.state != 'in_transfer':
            raise ValueError('only freight in an open transfer can be landed')
        freight.visit_id = target_visit_id
        freight.state = 'on_vehicle'
        freight.location = 'vehicle'
        freight.bound_position_mm = transfer.position_mm
        freight.observations.append(dict(
            transferred_from=transfer.source_visit_id, transfer=transfer.id,
            landing_position_mm=transfer.position_mm, at=transfer.completed_at))
        if freight.cargo.id not in target.cargo_ids:
            target.cargo_ids = target.cargo_ids + (freight.cargo.id,)
        source.cargo_ids = tuple(key for key in source.cargo_ids
                                 if key != freight.cargo.id)
        return freight

    def return_transfer(self, transfer):
        """Put the pallet back at its marked position on the source vehicle."""
        freight = self.item(transfer.source_visit_id, transfer.item_id)
        if freight.state != 'in_transfer':
            raise ValueError('only freight in an open transfer can be returned')
        freight.state = 'on_vehicle'
        freight.location = 'vehicle'
        freight.bound_position_mm = None
        return freight
