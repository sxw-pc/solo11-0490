# Facility Dock Readiness

A Python 3.10+ library for assessing unloads, reserving dock time, and controlling arrival and completion. It uses the standard library and stores state in a `Facility` instance for its lifetime. Share that instance among callers managing the same facility.

```python
from datetime import datetime, timezone
from dock_readiness import Dock, Envelope, Facility, Inspection, Window

limits = Envelope(length=16, width=3, height=5, mass=18000)
facility = Facility([Dock('A', limits, {'lift'})])
start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)
end = start.replace(hour=10)
slot = Window(start, end)
facility.record_inspection(Inspection('A', 'lift', slot, passed=True))
booking = facility.reserve('A', Envelope(12, 2.5, 4, 12000), slot)
facility.arrive(booking.id, start)
facility.complete(booking.id, end)
```

Dimensions are measured in metres and mass in kilograms. Limits are inclusive. Time windows use timezone-aware timestamps and include their start while excluding their end. Each inspection starts at the check time and applies until expiry or until a newer check for that equipment takes over. Missing results and explicit `None` outcomes represent unknown readiness. All configured equipment needs continuous passing evidence for the appointment. At arrival, checks known as of the arrival time must cover the remaining window.

`assess` returns readiness issues without changing state. `reserve`, `arrive`, `cancel`, and `complete` return immutable reservation snapshots and raise `Rejected` on a business rule violation. `get` fetches the current snapshot. Cancelling a pending reservation releases its slot. Arrival occupies the dock until completion, including when the booked end has passed. Arrival timestamps must follow the dock’s recorded completion history. A rejected arrival leaves the reservation pending and can be retried during its window.

Run the baseline with `python -m unittest`.

## Freight operations

`Terminal` extends `Facility` with actual freight handling. Existing callers can
continue using `Facility` without freight records. A `Terminal` reservation can
also complete normally until an occupied reservation has an opened freight visit;
after that the vehicle must leave through the recorded cargo handover and bay
clearance procedure. Reservation, dock evidence and freight writes share one lock.

The freight service has separate business ledgers:

* `cargo.py` separates a declared manifest, a number physically scanned on a
  vehicle, an acknowledged shortage, retained freight, landed freight and quality
  acceptance. A shortage cannot erase freight already physically observed.
* `storage.py` counts destination claims, landed uninspected freight and
  quarantined freight against mass and pallet capacity. A closed zone cannot
  receive another pallet. Flammable and oxidizing freight cannot share a zone,
  even when that zone is licensed for both. Acceptance does not create space.
* `fleet.py` uses physical mobile-unit identities across docks, operator skills,
  shift windows and the latest current equipment check. A suspended move keeps
  both its mobile unit and its operator occupied until the load is secured or
  another qualified pair physically takes over.
* `lifting.py` records lift, pause, redirection, rescue handoff, landing and return
  to the vehicle. Integer kilograms and millimetres give exact rational front and
  rear support reactions. Both the current and remaining vehicle load must keep
  positive support contact without overloading a support. This is a static
  two-support model, not a vehicle dynamics certification or unload-order solver.
* `handover.py` records the driver and a distinct receiving witness for seal,
  shortage, retained-freight and quality differences. An acknowledged damaged
  pallet may remain in terminal quarantine when its vehicle leaves; it cannot
  become allocatable merely because the receipt was signed.

The immutable input values are `Cargo`, `Zone`, `MobileUnit`, `Operator` and
`VehicleProfile`, exported alongside `Terminal`. Cargo positions and vehicle
support coordinates use integer millimetres from the front of the deck. Masses
use integer kilograms. `Zone.pallet_spaces` is a physical occupancy count, not a
count of acceptable stock. The original `Envelope` remains in metres/kilograms.
Operator and inspection intervals are half-open timezone-aware `Window` values.

All freight writes use `terminal.perform(action, request_id, **arguments)`.
The request ID belongs to that terminal instance; replaying the exact action and
input returns the original response even after the cargo advances. Changing the
action or input for a saved ID is refused. Rejected writes restore every affected
ledger and leave the same request ID available for corrected input. Query results
are detached snapshots and cannot mutate terminal state.

| Action | Arguments |
|---|---|
| `open_visit` | `reservation_id, visit_id, vehicle_id, driver_id, expected_seal, observed_seal, profile, cargo, at` |
| `scan` | `visit_id, item_id, evidence, at` |
| `shortage` | `visit_id, item_id, evidence, at` |
| `retain` | `visit_id, item_id, reason, at` |
| `inspect_cargo` | `visit_id, item_id, passed, observation, at` |
| `inspect_mobile` | `unit_id, at, expires, passed, evidence` |
| `start_unload` | `visit_id, item_id, movement_id, destination, unit_id, operator_id, at` |
| `pause_unload` | `movement_id, reason, at` |
| `reassign_unload` | `movement_id, unit_id, operator_id, evidence, at` |
| `redirect_unload` | `movement_id, destination, evidence, at` |
| `finish_unload` / `return_unload` | `movement_id, evidence, at` |
| `close_zone` / `reopen_zone` | `zone_id, reason` / `zone_id, evidence` |
| `relocate` | `visit_id, item_id, destination, evidence, at` |
| `acknowledge` | `visit_id, difference, driver_id, receiver_id, explanation, at` |
| `sign_handover` | `visit_id, driver_id, receiver_id, at` |
| `reopen_handover` | `visit_id, reason, at` |
| `clear_bay` | `visit_id, witness, evidence, at` |
| `depart` | `visit_id, at` |
| `start_transfer` | `source_visit_id, target_visit_id, item_id, movement_id, position_mm, source_driver_id, target_driver_id, source_vehicle_id, target_vehicle_id, unit_id, operator_id, at` |
| `finish_transfer` | `movement_id, driver_id, witness_id, evidence, at` |
| `return_transfer` | `movement_id, witness_id, evidence, at` |

Before the first lift every manifest line must be physically scanned or recorded
as a shortage. An unseen declared pallet cannot act as a counterweight. One
vehicle can have only one unresolved lift. Starting a lift commits floor space
and handling resources together; it removes that pallet from the remaining
vehicle load. A pause does not erase that movement or free its destination.
Landing requires current dock and mobile-unit checks. Recovery can change a
paused move's physical handlers or destination, or put the same numbered pallet
back at its marked vehicle position. Those actions leave an event history.

`relocate` records a completed, witnessed move between floor zones. It does not
schedule a mobile handling resource. Quality acceptance/hold survives relocation.
An already signed handover must be reopened before any cargo correction; once
the bay has been cleared it cannot be reopened through the cargo service. The
driver cannot be their own receiving or bay-clearance witness. These are recorded
business identities, not a network authentication system.

### Direct vehicle-to-vehicle transfer

`start_transfer` moves one numbered pallet from the deck of a vehicle at one
dock to the confirmed landing point on the deck of another arrived vehicle. The
source driver, the receiving driver and the receiving vehicle are recorded on
the transfer. The terminal chooses the *actual-load* protection policy: it does
not freeze the receiving deck for the duration of the transfer. Every request
that could change either deck is checked against the state it would leave
behind, so unrelated unloads stay available while they remain compatible with
the landing.

Before the lift, both visits must be open, arrived, still occupying their docks
and fully counted, and neither may have another lift unresolved. The source
deck is checked with and without the pallet, and the receiving deck is checked
with its current physical freight and with the pallet at the confirmed position.
The landing point must lie on the receiving deck and the resulting gross mass
must stay within the receiving reservation's mass limit. If the landing cannot
be honoured (for example a receiving rear support limit of 3999 kg against the
4000 kg landing), the pallet stays on the source vehicle and no transfer,
destination claim or handling lease is recorded.

Once accepted, the receiving visit query exposes the destination (receiving
visit, vehicle and landing coordinate) while each vehicle's reaction query still
uses only physically present freight. Any later `start_unload` on either vehicle
is checked against the deck it would leave, so once the receiving deck would
become unable to take the pallet the ordinary unload is refused even if the
unload itself is safe on the current load. Unload completion does not need a
separate re-check because the same guard already excludes the completing
pallet. Both vehicles keep their handling resources until the transfer resolves,
and neither may depart while it is open.

`finish_transfer` requires the receiving driver plus a distinct witness. Only
then is the pallet booked on the receiving visit at its new position and the
handling pair released; a receiving lift still unresolved must be settled first. `return_transfer` puts the pallet back at
its marked position on the source vehicle under a distinct witness, clears the
destination promise and releases the handling pair without disturbing work
already landed. The source can sign, clear and depart while the pallet is in
transfer; its receipt names the receiving visit, vehicle and landing point. The
receiving vehicle then unloads the pallet through the ordinary `start_unload`
and landing entrance at its actual receiving position. The transfer request IDs
replay their saved answers like every other freight write.

`visit_status`, `zone_status`, `handling_status` and `available_cargo` expose the
work result. Available cargo must be landed, accepted and in an open zone. Vehicle
reaction queries use physically scanned/retained freight; the full-manifest guard
is enforced before a lift. The freight action clock cannot move backwards within
a visit. Rejected dock arrivals still use the original reservation retry rules.
`transfers`, `transfer_status` and `landing_status` expose transfer history,
one transfer and whether its confirmed landing point can still be honoured
against the receiving deck as it stands.

The service is intentionally in-process, like the original `Facility`; it does
not promise recovery after the Python process is lost. Paused physical work and
lost-response retries recover within the shared terminal instance. No network,
external credentials or third-party Python packages are required.

Run `python -B -m dock_readiness demo` for a fictional unload with a damaged
pallet: the vehicle completes its receipt and leaves, the pallet remains in the
receiving zone, and allocatable cargo remains empty. Run `python -B -m unittest
-v` for the original reservation tests and the freight acceptance, support-load,
resource contention, storage, interruption, handover and replay tests.
