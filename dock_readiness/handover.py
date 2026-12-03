"""Driver acknowledgements and immutable cargo handovers before vehicle release."""

from copy import deepcopy

from .cargo import text

# A visit whose vehicle left under a witnessed early release stays open for yard
# re-inspection, difference acknowledgement and the eventual signed receipt.
OPEN_STATES = ('working', 'early_departed')


def acknowledge(visit, key, driver_id, receiver_id, explanation):
    if visit.state not in OPEN_STATES:
        raise ValueError('handover is already signed')
    if driver_id != visit.driver_id or driver_id == receiver_id:
        raise ValueError('driver and receiving witness must be distinct and match the visit')
    record = visit.discrepancies[key]
    if record['acknowledgement'] is not None:
        raise ValueError('difference has already been acknowledged')
    record['acknowledgement'] = dict(driver=text(driver_id), receiver=text(receiver_id),
                                     explanation=text(explanation))
    return dict(record)


def sign(visit, freight, movements, driver_id, receiver_id, at):
    if visit.state not in OPEN_STATES:
        raise ValueError('visit is not awaiting handover')
    if driver_id != visit.driver_id or driver_id == receiver_id:
        raise ValueError('driver and receiving witness must be distinct and match the visit')
    if any(item.state not in ('accepted', 'quarantined', 'retained', 'shortage') for item in freight):
        raise ValueError('manifest still contains unresolved physical cargo')
    if any(movement.state in ('lifting', 'paused') for movement in movements):
        raise ValueError('freight is still in a handling movement')
    if any(value['acknowledgement'] is None for value in visit.discrepancies.values()):
        raise ValueError('cargo differences require driver and receiver acknowledgement')
    receipt = dict(number=len(visit.handovers) + 1, driver=text(driver_id), receiver=text(receiver_id),
                   at=at, cargo={item.cargo.id: dict(state=item.state, location=item.location)
                                 for item in freight}, differences=deepcopy(visit.discrepancies))
    if visit.early_release is not None:
        # The receipt states the actual disposition and landing at signing time; it
        # also carries the untouched departure evidence plus the witnessed custody
        # chain so every signed pallet can be traced back to the release record.
        receipt['early_release'] = dict(
            witness=visit.early_release['witness'],
            evidence=visit.early_release['evidence'],
            departed_at=visit.early_release['departed_at'],
            cargo=deepcopy(visit.early_release['cargo']),
            relocations=deepcopy(visit.early_release['relocations']),
        )
    visit.handovers.append(receipt)
    visit.state = 'signed'
    return receipt


def reopen(visit, at, reason):
    if visit.state != 'signed' or visit.bay_clear is not None:
        raise ValueError('only an uncleared signed handover can be reopened')
    visit.handovers[-1]['withdrawn'] = dict(at=at, reason=text(reason))
    visit.state = 'working'
    return dict(visit.handovers[-1])
