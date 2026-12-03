"""Driver acknowledgements and immutable cargo handovers before vehicle release."""

from copy import deepcopy

from .cargo import text


def acknowledge(visit, key, driver_id, receiver_id, explanation):
    if visit.state != 'working':
        raise ValueError('handover is already signed')
    if driver_id != visit.driver_id or driver_id == receiver_id:
        raise ValueError('driver and receiving witness must be distinct and match the visit')
    record = visit.discrepancies[key]
    if record['acknowledgement'] is not None:
        raise ValueError('difference has already been acknowledged')
    record['acknowledgement'] = dict(driver=text(driver_id), receiver=text(receiver_id),
                                     explanation=text(explanation))
    return dict(record)


def sign(visit, freight, movements, driver_id, receiver_id, at, partials=None):
    if visit.state != 'working':
        raise ValueError('visit is not awaiting handover')
    if driver_id != visit.driver_id or driver_id == receiver_id:
        raise ValueError('driver and receiving witness must be distinct and match the visit')
    resolved_states = ('accepted', 'quarantined', 'retained', 'shortage', 'partial_received')
    if any(item.state not in resolved_states for item in freight):
        raise ValueError('manifest still contains unresolved physical cargo')
    if any(movement.state in ('lifting', 'paused') for movement in movements):
        raise ValueError('freight is still in a handling movement')
    if any(value['acknowledgement'] is None for value in visit.discrepancies.values()):
        raise ValueError('cargo differences require driver and receiver acknowledgement')
    # Snapshot the partial receipts as they stand at signing. A split witnessed
    # later (or already recorded before signing) must not rewrite this credential.
    partial_receipts = [receipt.snapshot() for receipt in (partials or {}).values()]
    receipt = dict(number=len(visit.handovers) + 1, driver=text(driver_id), receiver=text(receiver_id),
                   at=at, cargo={item.cargo.id: dict(state=item.state, location=item.location)
                                 for item in freight}, differences=deepcopy(visit.discrepancies),
                   partial_receipts=partial_receipts)
    visit.handovers.append(receipt)
    visit.state = 'signed'
    return receipt


def reopen(visit, at, reason):
    if visit.state != 'signed' or visit.bay_clear is not None:
        raise ValueError('only an uncleared signed handover can be reopened')
    visit.handovers[-1]['withdrawn'] = dict(at=at, reason=text(reason))
    visit.state = 'working'
    return dict(visit.handovers[-1])
