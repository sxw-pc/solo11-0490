"""The two-adjacent-appointment early-departure drill, as a runnable transcript.

Run with ``python -B -m dock_readiness early-demo``. It walks the chosen field
trade-off — a witnessed whole-pallet relocation chain appended to the departure
record — and records every public operation return plus the R/S/G zone states.
Refused operations are captured as steps instead of aborting the transcript.
"""

from datetime import datetime, timedelta, timezone

from .cargo import Cargo
from .fleet import MobileUnit, Operator
from .lifting import VehicleProfile
from .models import Dock, Envelope, Inspection, Window
from .storage import Zone
from .terminal import Terminal


def early_demo():
    start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc)

    def at(minutes):
        return start + timedelta(minutes=minutes)

    load = Envelope(10, 3, 4, 10000)
    terminal = Terminal(
        [Dock('D1', load, {'restraint'}), Dock('D2', load, {'restraint'})],
        # R holds exactly one pallet; A fills it; S can legally receive A.
        [Zone('R', 5000, 1), Zone('S', 5000, 5), Zone('G', 5000, 5)],
        [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
        [Operator('O1', {'lift'}, Window(at(0), at(120))),
         Operator('O2', {'lift'}, Window(at(0), at(120)))])
    for dock in ('D1', 'D2'):
        terminal.record_inspection(Inspection(dock, 'restraint', Window(at(0), at(120)), True))
    terminal.perform('inspect_mobile', 'demo-m1', unit_id='F1', at=at(0), expires=at(120),
                     passed=True, evidence='daily physical check')
    terminal.perform('inspect_mobile', 'demo-m2', unit_id='F2', at=at(0), expires=at(120),
                     passed=True, evidence='daily physical check')
    profile = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)

    steps = []
    sequence = 0

    def step(name, action=None, request_id=None, **arguments):
        nonlocal sequence
        sequence += 1
        request_id = request_id or f'demo-{sequence}'
        try:
            if action is None:
                result = arguments.pop('_call')()
            else:
                result = terminal.perform(action, request_id, **arguments)
            steps.append(dict(step=name, request_id=request_id, ok=True, result=result))
            return result
        except Exception as exc:  # The drill intentionally exercises refused operations.
            steps.append(dict(step=name, request_id=request_id, ok=False,
                              error=type(exc).__name__,
                              issues=list(getattr(exc, 'issues', ())), message=str(exc)))
            return None

    def zones():
        return {zone: terminal.zone_status(zone) for zone in ('R', 'S', 'G')}

    # --- Another truck (V3) completes the original flow with qualified C in G. ---
    b3 = terminal.reserve('D2', load, Window(at(0), at(30)))
    terminal.arrive(b3.id, at(0))
    step('V3 open visit (other truck)', 'open_visit', reservation_id=b3.id, visit_id='V3',
         vehicle_id='TRUCK-3', driver_id='DRIVER-V3', expected_seal='SEAL-3',
         observed_seal='SEAL-3', profile=profile, cargo=[Cargo('C', 800, 3000)], at=at(0))
    step('V3 scan C', 'scan', visit_id='V3', item_id='C', evidence='C seen', at=at(1))
    step('V3 lift C to G', 'start_unload', visit_id='V3', item_id='C', movement_id='M-C',
         destination='G', unit_id='F2', operator_id='O2', at=at(2))
    step('V3 land C', 'finish_unload', movement_id='M-C', evidence='C in G', at=at(3))
    step('V3 accept C', 'inspect_cargo', visit_id='V3', item_id='C', passed=True,
         observation='C accepted', at=at(4))
    step('V3 sign', 'sign_handover', visit_id='V3', driver_id='DRIVER-V3',
         receiver_id='receiver-1', at=at(5))
    step('V3 clear bay', 'clear_bay', visit_id='V3', witness='marshal-wang',
         evidence='D2 clear', at=at(6))
    step('V3 depart (original order)', 'depart', visit_id='V3', at=at(7))

    # --- First truck V1: emptied, A landed in R and accepted before release. ---
    b1 = terminal.reserve('D1', load, Window(at(0), at(40)))
    terminal.arrive(b1.id, at(0))
    step('V1 open with unconfirmed seal difference', 'open_visit', reservation_id=b1.id,
         visit_id='V1', vehicle_id='TRUCK-1', driver_id='DRIVER-V1',
         expected_seal='SEAL-EXPECTED-1', observed_seal='SEAL-OBSERVED-1',
         profile=profile, cargo=[Cargo('A', 1000, 4000)], at=at(0))
    step('V1 scan A', 'scan', visit_id='V1', item_id='A', evidence='A seen on vehicle', at=at(1))
    step('V1 lift A to R', 'start_unload', visit_id='V1', item_id='A', movement_id='M-A',
         destination='R', unit_id='F1', operator_id='O1', at=at(2))
    step('V1 land A in R', 'finish_unload', movement_id='M-A', evidence='A in R', at=at(3))
    step('V1 accept A before early release', 'inspect_cargo', visit_id='V1', item_id='A',
         passed=True, observation='accepted before departure', at=at(4))

    # --- Adjacent second appointment V2, window 40-90. ---
    b2 = terminal.reserve('D1', load, Window(at(40), at(90)))
    step('V2 first arrival at window start (40m): refused, V1 still occupies',
         _call=lambda: terminal.arrive(b2.id, at(40)))

    release_args = dict(visit_id='V1', witness='OFFICER-ZHOU',
                        evidence='empty truck; A in R; restraint released; duty officer witnessed',
                        at=at(45))
    released = step('V1 witnessed early departure at 45m', 'early_depart',
                    request_id='early-v1', **release_args)
    step('V2 retry arrival stamped 44m (before actual release): refused',
         _call=lambda: terminal.arrive(b2.id, at(44)))
    step('V2 arrival at actual release time 45m: occupies',
         _call=lambda: terminal.arrive(b2.id, at(45)))

    step('V2 open visit', 'open_visit', reservation_id=b2.id, visit_id='V2',
         vehicle_id='TRUCK-2', driver_id='DRIVER-V2', expected_seal='SEAL-2',
         observed_seal='SEAL-2', profile=profile, cargo=[Cargo('B', 1200, 4000)], at=at(45))
    step('V2 scan B', 'scan', visit_id='V2', item_id='B', evidence='B seen', at=at(46))
    step('V2 attempt B lift into full R before A moves: refused by floor capacity',
         'start_unload', visit_id='V2', item_id='B', movement_id='M-B',
         destination='R', unit_id='F1', operator_id='O1', at=at(47))

    # --- Chosen approach: witnessed chain relocation A R -> S. ---
    moved = step('Witnessed A relocation R -> S chained to departure record',
                 'relocate_handover', visit_id='V1', item_id='A', destination='S',
                 witness='KEEPER-LIN', evidence='intact pallet move with duty witness; tag photo',
                 at=at(48))
    step('V2 lift compliant B into freed R', 'start_unload', visit_id='V2', item_id='B',
         movement_id='M-B', destination='R', unit_id='F1', operator_id='O1', at=at(49))
    step('V2 land B in R', 'finish_unload', movement_id='M-B', evidence='B in R', at=at(50))

    zones_before_sign = zones()
    available_pending = terminal.available_cargo()

    # --- Re-inspection at S and the late two-party handover. ---
    step('V1 re-inspect A at S as qualified', 'inspect_cargo', visit_id='V1', item_id='A',
         passed=True, observation='re-inspection at S matches witnessed pallet A', at=at(51))
    step('Direct V1 sign with unconfirmed seal: refused', 'sign_handover',
         request_id='sign-v1-early', visit_id='V1', driver_id='DRIVER-V1',
         receiver_id='receiver-1', at=at(52))
    step('Confirm seal difference with driver and receiver', 'acknowledge',
         visit_id='V1', difference='seal', driver_id='DRIVER-V1',
         receiver_id='receiver-1', explanation='joint seal variance confirmation', at=at(53))
    receipt = step('V1 sign handover after confirmation', 'sign_handover',
                   request_id='sign-v1-final', visit_id='V1', driver_id='DRIVER-V1',
                   receiver_id='receiver-1', at=at(54))

    replay = step('Replay successful early departure with original request id',
                  'early_depart', request_id='early-v1', **release_args)
    replay_matches = bool(released is not None and replay == released)

    available_after_sign = terminal.available_cargo()

    # --- V2 finishes its ordinary flow while keeping the drill moving. ---
    step('V2 accept B', 'inspect_cargo', visit_id='V2', item_id='B', passed=True,
         observation='B accepted in R', at=at(55))
    step('V2 sign', 'sign_handover', visit_id='V2', driver_id='DRIVER-V2',
         receiver_id='receiver-1', at=at(56))
    step('V2 clear bay', 'clear_bay', visit_id='V2', witness='marshal-wang',
         evidence='D1 clear after V2', at=at(57))
    v2_departure = step('V2 depart via original order', 'depart', visit_id='V2', at=at(58))

    return dict(
        transcript=steps,
        zones_before_v1_sign=zones_before_sign,
        zones_final=zones(),
        available_while_v1_pending=[row['cargo']['id'] for row in available_pending],
        available_after_v1_sign=[row['cargo']['id'] for row in available_after_sign],
        v1_receipt_cargo=(receipt or {}).get('cargo') if receipt else None,
        v1_departure_evidence=(terminal.visit_status('V1')['visit'].get('early_release')),
        replay_returns_original=replay_matches,
        v2_departure=(v2_departure or {}).get('reservation') if v2_departure else None,
    )
