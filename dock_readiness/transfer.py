"""Direct transfer of one numbered pallet between two arrived vehicles.

The cargo ledger still owns the pallet.  A transfer is a physical movement
between two decks; it is not a floor destination and therefore never claims
storage space.  The landing position is the point the two drivers confirmed
before the lift.
"""

from dataclasses import asdict, dataclass, field
from copy import deepcopy

from .cargo import text


@dataclass
class Transfer:
    id: str
    source_visit_id: str
    target_visit_id: str
    item_id: str
    position_mm: int
    source_driver_id: str
    target_driver_id: str
    source_vehicle_id: str
    target_vehicle_id: str
    target_reservation_id: str
    source_position_mm: int
    started_at: object
    state: str = 'lifting'
    completed_at: object = None
    witness: str | None = None
    events: list = field(default_factory=list)

    def __post_init__(self):
        text(self.id)
        if type(self.position_mm) is not int or self.position_mm < 0:
            raise ValueError('landing position must be a nonnegative integer millimetre')

    def snapshot(self):
        """One response serves older readers through a few stable aliases."""
        result = asdict(self)
        result['movement_id'] = self.id
        result['landing_position_mm'] = self.position_mm
        result['target_position_mm'] = self.position_mm
        result['receiver_id'] = self.target_driver_id
        result['receiving_visit_id'] = self.target_visit_id
        result['receiving_visit'] = self.target_visit_id
        result['target_visit'] = self.target_visit_id
        result['target_vehicle'] = self.target_vehicle_id
        result['source_visit'] = self.source_visit_id
        result['source_vehicle'] = self.source_vehicle_id
        result['target_reservation'] = self.target_reservation_id
        return result


class TransferLedger:
    def __init__(self):
        self.transfers = {}

    def add(self, transfer):
        if transfer.id in self.transfers:
            raise ValueError('transfer ID already exists')
        self.transfers[transfer.id] = transfer
        return transfer

    def get(self, transfer_id):
        return self.transfers[transfer_id]

    def snapshot(self, transfer_id):
        return deepcopy(self.transfers[transfer_id].snapshot())

    def all_snapshots(self):
        return [deepcopy(row.snapshot()) for row in self.transfers.values()]
