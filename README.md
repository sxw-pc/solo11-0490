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
* `tally.py` counts physically present pallets under temporary numbers while
  their label identity is open. The group is accepted only while its manifest
  lines and pallets still match one-to-one; later evidence can only narrow the
  remaining correspondences and is rejected as a whole if the match breaks,
  including for pallets already landed.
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
| `tally_group` | `visit_id, group_id, witness, pallets, at` |
| `identify_group` | `visit_id, group_id, restrictions, evidence, at` |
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

Before the first lift every manifest line must be physically scanned or recorded
as a shortage. An unseen declared pallet cannot act as a counterweight. One
vehicle can have only one unresolved lift. Starting a lift commits floor space
and handling resources together; it removes that pallet from the remaining
vehicle load. A pause does not erase that movement or free its destination.
Landing requires current dock and mobile-unit checks. Recovery can change a
paused move's physical handlers or destination, or put the same numbered pallet
back at its marked vehicle position. Those actions leave an event history.

When labels are unreadable, `tally_group` counts the physical pallets under
temporary numbers before their identity is known: each entry carries its
observed deck position, the manifest lines it may still be (general
single-pallet cargo only, one unresolved group per vehicle) and a receiving
witness who is not the driver. Tallied lines count as physically observed, so
they cannot be scanned again or declared short. Vehicle reactions are then
evaluated over every remaining correspondence rather than one guessed mass —
two pallets that must be A and B together never weigh more than A+B — while
lifting equipment must cover the lifted pallet's greatest possible mass, and
`start_unload` accepts the temporary numbers directly. A zone commits the
worst-case joint mass of a group's pallets under the remaining
correspondences and reports that committed figure separately from the
confirmed mass; a refusal says whether capacity truly ran out or only waits
on identification. `identify_group` records later evidence and never redoes a
lift or a landing; once a pallet's identity settles, its manifest line takes
over its physical whereabouts at the registered position. Named acceptance,
retention and handover signing wait for that point, while pause, redirection
and safe return keep working under the remaining correspondences.

`relocate` records a completed, witnessed move between floor zones. It does not
schedule a mobile handling resource. Quality acceptance/hold survives relocation.
An already signed handover must be reopened before any cargo correction; once
the bay has been cleared it cannot be reopened through the cargo service. The
driver cannot be their own receiving or bay-clearance witness. These are recorded
business identities, not a network authentication system.

`visit_status`, `zone_status`, `handling_status` and `available_cargo` expose the
work result. Available cargo must be landed, accepted and in an open zone. Vehicle
reaction queries use physically scanned/retained freight; the full-manifest guard
is enforced before a lift. The freight action clock cannot move backwards within
a visit. Rejected dock arrivals still use the original reservation retry rules.

The service is intentionally in-process, like the original `Facility`; it does
not promise recovery after the Python process is lost. Paused physical work and
lost-response retries recover within the shared terminal instance. No network,
external credentials or third-party Python packages are required.

Run `python -B -m dock_readiness demo` for a fictional unload with a damaged
pallet: the vehicle completes its receipt and leaves, the pallet remains in the
receiving zone, and allocatable cargo remains empty. Run `python -B -m unittest
-v` for the original reservation tests and the freight acceptance, support-load,
resource contention, storage, interruption, handover and replay tests.
