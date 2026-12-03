"""End-to-end drill for the duty-officer witnessed early-departure flow.

The scenario uses one dock with two adjacent appointments:

* V1 (window 0-40m) is emptied early: its only pallet A lands in zone R and is
  accepted before release; a seal difference stays unconfirmed.
* V2 (window 40-90m) is the next appointment carrying compliant pallet B meant
  for R. Its first arrival at 40m is refused because V1 still occupies the dock.
* V1 leaves under a witnessed early departure at 45m; the reservation is completed
  through the original Facility path, so arrivals stamped before 45m are refused
  and V2 arrives at 45m.
* The chosen field trade-off is the witnessed whole-pallet relocation chain:
  A moves R -> S with a station witness and the link is appended to the departure
  record. Only then can B be claimed into the one-space R zone.
* V1's re-inspection and the two-party seal confirmation finish afterwards; the
  signed receipt records A at S while the departure witness still records R.
* A accepted after signature becomes allocatable; a damaged re-inspection instead
  leaves A quarantined. Replaying the successful early-departure request returns
  the original reply and leaves V2's occupancy untouched.

Every assertion goes through the public ``Terminal.perform`` commands and the
public ``visit_status`` / ``zone_status`` / ``available_cargo`` reads.
"""

from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Status, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class EarlyReleaseDrillTests(unittest.TestCase):
    def setUp(self):
        self.seq = 0
        self.load = Envelope(10, 3, 4, 10000)
        # R has exactly one pallet space so accepted A fills it; S legally takes A;
        # G holds the unrelated qualified cargo of another completed vehicle.
        self.terminal = Terminal(
            [Dock('D1', self.load, {'restraint'}), Dock('D2', self.load, {'restraint'})],
            [Zone('R', 5000, 1), Zone('S', 5000, 5), Zone('G', 5000, 5)],
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(120))),
             Operator('O2', {'lift'}, Window(at(0), at(120)))])
        for dock in ('D1', 'D2'):
            self.terminal.record_inspection(
                Inspection(dock, 'restraint', Window(at(0), at(120)), True))
        for unit in ('F1', 'F2'):
            self.do('inspect_mobile', unit_id=unit, at=at(0), expires=at(120),
                    passed=True, evidence='daily physical check')
        self.profile = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)

    def do(self, action, request_id=None, **arguments):
        self.seq += 1
        return self.terminal.perform(action, request_id or f'r{self.seq}', **arguments)

    def available_ids(self, zone_id=None):
        return sorted(row['cargo']['id']
                      for row in self.terminal.available_cargo(zone_id))

    def complete_other_truck(self):
        """V3 on D2 follows the original sign/clear/depart order with qualified C in G."""
        booking = self.terminal.reserve('D2', self.load, Window(at(0), at(30)))
        self.terminal.arrive(booking.id, at(0))
        self.do('open_visit', reservation_id=booking.id, visit_id='V3',
                vehicle_id='TRUCK-3', driver_id='DRIVER-V3',
                expected_seal='SEAL-3', observed_seal='SEAL-3',
                profile=self.profile, cargo=[Cargo('C', 800, 3000)], at=at(0))
        self.do('scan', visit_id='V3', item_id='C', evidence='C number seen on vehicle', at=at(1))
        self.do('start_unload', visit_id='V3', item_id='C', movement_id='M-C',
                destination='G', unit_id='F2', operator_id='O2', at=at(2))
        self.do('finish_unload', movement_id='M-C', evidence='C landed in G', at=at(3))
        self.do('inspect_cargo', visit_id='V3', item_id='C', passed=True,
                observation='C accepted', at=at(4))
        self.do('sign_handover', visit_id='V3', driver_id='DRIVER-V3',
                receiver_id='receiver-1', at=at(5))
        self.do('clear_bay', visit_id='V3', witness='marshal-wang',
                evidence='D2 walkway clear', at=at(6))
        self.do('depart', visit_id='V3', at=at(7))
        return booking

    def prepare_shared_input(self):
        """Build the identical input set used by every drill variant."""
        b3 = self.complete_other_truck()
        b1 = self.terminal.reserve('D1', self.load, Window(at(0), at(40)))
        self.terminal.arrive(b1.id, at(0))
        # The seal mismatch is recorded at opening and only confirmed much later.
        self.do('open_visit', reservation_id=b1.id, visit_id='V1',
                vehicle_id='TRUCK-1', driver_id='DRIVER-V1',
                expected_seal='SEAL-EXPECTED-1', observed_seal='SEAL-OBSERVED-1',
                profile=self.profile, cargo=[Cargo('A', 1000, 4000)], at=at(0))
        self.do('scan', visit_id='V1', item_id='A', evidence='A number seen on vehicle', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='A', movement_id='M-A',
                destination='R', unit_id='F1', operator_id='O1', at=at(2))
        self.do('finish_unload', movement_id='M-A', evidence='A landed in R and forks clear', at=at(3))
        # A is already accepted as qualified BEFORE the early departure.
        self.do('inspect_cargo', visit_id='V1', item_id='A', passed=True,
                observation='receiving acceptance before release', at=at(4))
        b2 = self.terminal.reserve('D1', self.load, Window(at(40), at(90)))
        return dict(b3=b3, b1=b1, b2=b2)

    def release_and_move_a(self, ctx):
        """Drive V1 through early release, V2 arrival and the R->S chain move.

        Leaves V2 with B landed in R and still occupying D1.
        """
        b2 = ctx['b2']
        # V2's window has started; its first arrival is rejected while V1 holds D1.
        with self.assertRaises(Rejected) as caught:
            self.terminal.arrive(b2.id, at(40))
        self.assertIn('dock_occupied', caught.exception.issues)

        release_args = dict(visit_id='V1', witness='OFFICER-ZHOU',
                             evidence='truck empty; A landed in R; restraint released and '
                                      'walkway clear; duty officer witnessed actual departure',
                             at=at(45))
        released = self.terminal.perform('early_depart', 'early-v1-release', **release_args)

        # The release moves no cargo: accepted A still occupies its witnessed R slot,
        # but the pending signature keeps it out of available_cargo; C stays allocatable.
        self.assertEqual(self.terminal.zone_status('R')['physical'], ['A'])
        self.assertEqual(self.terminal.zone_status('R')['spaces_committed'], 1)
        self.assertEqual(self.available_ids(), ['C'])

        # An arrival stamped before the actual release time is still refused ...
        with self.assertRaises(Rejected) as caught:
            self.terminal.arrive(b2.id, at(44))
        self.assertIn('arrival_before_last_completion', caught.exception.issues)
        # ... and at the actual departure instant, inside the window, it occupies.
        self.assertEqual(self.terminal.arrive(b2.id, at(45)).status, Status.OCCUPIED)

        self.do('open_visit', reservation_id=b2.id, visit_id='V2',
                vehicle_id='TRUCK-2', driver_id='DRIVER-V2',
                expected_seal='SEAL-2', observed_seal='SEAL-2',
                profile=self.profile, cargo=[Cargo('B', 1200, 4000)], at=at(45))
        self.do('scan', visit_id='V2', item_id='B', evidence='B number seen', at=at(46))
        # A fills R's single pallet space, so B cannot be claimed into R yet.
        before_r = self.terminal.zone_status('R')
        with self.assertRaises(ValueError) as caught:
            self.do('start_unload', visit_id='V2', item_id='B', movement_id='M-B',
                    destination='R', unit_id='F1', operator_id='O1', at=at(47))
        self.assertIn('storage pallet capacity exceeded', str(caught.exception))
        self.assertEqual(self.terminal.zone_status('R'), before_r)

        # Chosen trade-off: a witnessed whole-pallet relocation appends a chain
        # link (cargo, origin, destination, witness) to the departure record.
        moved = self.do('relocate_handover', visit_id='V1', item_id='A', destination='S',
                        witness='KEEPER-LIN',
                        evidence='forklift moved intact pallet A R to S; duty witness present; '
                                 'pallet tag photographed', at=at(48))
        self.assertEqual(moved['relocation']['from_zone'], 'R')
        self.assertEqual(moved['relocation']['to_zone'], 'S')

        # R now has real free capacity; the compliant B lift is accepted and lands.
        self.do('start_unload', visit_id='V2', item_id='B', movement_id='M-B',
                destination='R', unit_id='F1', operator_id='O1', at=at(49))
        self.do('finish_unload', movement_id='M-B', evidence='B landed in R', at=at(50))
        return dict(release_args=release_args, released=released)

    def test_full_early_release_handover_drill_with_relocation_chain(self):
        ctx = self.prepare_shared_input()
        b1, b2 = ctx['b1'], ctx['b2']
        handoff = self.release_and_move_a(ctx)
        release_args, released = handoff['release_args'], handoff['released']

        # --- Departure evidence and pending-sign state -----------------------
        self.assertEqual(self.terminal.get(b1.id).status, Status.COMPLETED)
        self.assertEqual(self.terminal.get(b1.id).completed_at, at(45))
        self.assertEqual(released['departed_at'], at(45))
        self.assertEqual(released['witness'], 'OFFICER-ZHOU')
        self.assertTrue(released['pending_sign'])
        visit_v1 = self.terminal.visit_status('V1')
        self.assertEqual(visit_v1['visit']['state'], 'early_departed')
        release = visit_v1['visit']['early_release']
        self.assertEqual(release['witness'], 'OFFICER-ZHOU')
        self.assertNotEqual(release['witness'], 'DRIVER-V1')
        self.assertEqual(release['departed_at'], at(45))
        # Per-item physical destination frozen at the actual departure instant.
        self.assertEqual(release['cargo'], {'A': dict(state='accepted', location='zone:R')})
        self.assertEqual(release['relocations'][0], dict(
            cargo_id='A', from_zone='R', to_zone='S', witness='KEEPER-LIN',
            evidence='forklift moved intact pallet A R to S; duty witness present; '
                     'pallet tag photographed', at=at(48)))
        # After the chained R -> S move and B landing, the zone states are exactly
        # what the public floor ledger reports: R holds B, S holds the same A.
        self.assertEqual(self.terminal.zone_status('R')['physical'], ['B'])
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])
        # A remains pending signature (now at S) so it cannot be taken from
        # available_cargo; the other completed truck's qualified C stays allocatable.
        self.assertEqual(self.available_ids(), ['C'])
        self.assertEqual(self.available_ids('G'), ['C'])
        self.assertEqual(self.terminal.available_cargo('S'), [])

        # --- Re-inspection of the SAME pallet now at S ------------------------
        reinspected = self.do('inspect_cargo', visit_id='V1', item_id='A', passed=True,
                              observation='re-inspection at S matches witnessed pallet A tag A',
                              at=at(51))
        self.assertEqual(reinspected['state'], 'accepted')
        self.assertEqual(reinspected['location'], 'zone:S')

        # --- Unconfirmed seal difference: direct signature is refused --------
        with self.assertRaises(ValueError):
            self.terminal.perform('sign_handover', 'sign-v1-too-early',
                                  visit_id='V1', driver_id='DRIVER-V1',
                                  receiver_id='receiver-1', at=at(52))
        visit_v1 = self.terminal.visit_status('V1')
        self.assertEqual(visit_v1['visit']['state'], 'early_departed')
        self.assertEqual(visit_v1['visit']['handovers'], [])
        self.assertIsNone(visit_v1['visit']['discrepancies']['seal']['acknowledgement'])
        self.assertEqual(self.available_ids(), ['C'])
        # The next appointment keeps its actual dock occupation.
        self.assertEqual(self.terminal.get(b2.id).status, Status.OCCUPIED)

        # --- Both parties confirm the seal, then sign -------------------------
        ack = self.do('acknowledge', visit_id='V1', difference='seal',
                      driver_id='DRIVER-V1', receiver_id='receiver-1',
                      explanation='driver and receiver jointly confirm the seal variance',
                      at=at(53))
        self.assertEqual(ack['acknowledgement']['driver'], 'DRIVER-V1')
        receipt = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                          receiver_id='receiver-1', at=at(54))
        # The receipt reflects the actual sign-time disposition and landing (S) ...
        self.assertEqual(receipt['cargo']['A'], dict(state='accepted', location='zone:S'))
        # ... and carries the untouched departure evidence (R) plus the chain.
        self.assertEqual(receipt['early_release']['cargo']['A'],
                         dict(state='accepted', location='zone:R'))
        self.assertEqual(receipt['early_release']['relocations'][0]['from_zone'], 'R')
        self.assertEqual(receipt['early_release']['relocations'][0]['to_zone'], 'S')
        visit_v1 = self.terminal.visit_status('V1')
        self.assertEqual(visit_v1['visit']['state'], 'signed')
        self.assertEqual(visit_v1['visit']['early_release']['cargo']['A'],
                         dict(state='accepted', location='zone:R'))
        # Signature converts the in-yard accepted A to allocatable at its current zone.
        self.assertEqual(self.available_ids(), ['A', 'C'])
        self.assertEqual(self.available_ids('S'), ['A'])

        # --- Idempotent replay of the successful early departure -------------
        replayed = self.terminal.perform('early_depart', 'early-v1-release', **release_args)
        self.assertEqual(replayed, released)
        visit_v1 = self.terminal.visit_status('V1')
        self.assertEqual(len(visit_v1['visit']['early_release']['relocations']), 1)
        self.assertEqual(self.terminal.get(b2.id).status, Status.OCCUPIED)
        # Same request id with changed input is a conflict, not a second release.
        with self.assertRaises(Rejected) as conflict:
            self.terminal.perform('early_depart', 'early-v1-release',
                                  **(release_args | {'evidence': 'different evidence'}))
        self.assertEqual(conflict.exception.issues, ('request_conflict',))

        # --- V2 finishes its own ordinary flow while the drill ends ---------
        self.do('inspect_cargo', visit_id='V2', item_id='B', passed=True,
                observation='B accepted in R', at=at(55))
        self.do('sign_handover', visit_id='V2', driver_id='DRIVER-V2',
                receiver_id='receiver-1', at=at(56))
        self.do('clear_bay', visit_id='V2', witness='marshal-wang',
                evidence='D1 clear after V2', at=at(57))
        v2_departure = self.do('depart', visit_id='V2', at=at(58))
        self.assertEqual(v2_departure['reservation']['status'], Status.COMPLETED)
        self.assertEqual(self.terminal.get(b2.id).status, Status.COMPLETED)
        self.assertEqual(self.terminal.get(b2.id).completed_at, at(58))
        self.assertEqual(self.terminal.zone_status('R')['physical'], ['B'])
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])
        self.assertEqual(self.available_ids(), ['A', 'B', 'C'])

    def test_damage_reinspection_after_release_signs_into_quarantine(self):
        ctx = self.prepare_shared_input()
        b2 = ctx['b2']
        self.release_and_move_a(ctx)

        # Re-inspection at S reclassifies the same pallet A as damaged.
        reinspected = self.do('inspect_cargo', visit_id='V1', item_id='A', passed=False,
                              observation='re-inspection at S finds a crushed edge', at=at(51))
        self.assertEqual(reinspected['state'], 'quarantined')
        self.assertEqual(reinspected['location'], 'zone:S')

        # Direct signature is refused while the seal and quality differences are open.
        with self.assertRaises(ValueError):
            self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                    receiver_id='receiver-1', at=at(52))
        self.assertEqual(self.terminal.get(b2.id).status, Status.OCCUPIED)
        self.assertEqual(self.available_ids(), ['C'])

        # Confirm the seal difference and the quality difference with both parties.
        self.do('acknowledge', visit_id='V1', difference='seal',
                driver_id='DRIVER-V1', receiver_id='receiver-1',
                explanation='seal variance confirmed', at=at(53))
        self.do('acknowledge', visit_id='V1', difference='quality:A',
                driver_id='DRIVER-V1', receiver_id='receiver-1',
                explanation='driver and receiver confirm damage; A stays quarantined',
                at=at(54))
        receipt = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                          receiver_id='receiver-1', at=at(55))

        # The receipt records the actual sign-time disposition and current landing.
        self.assertEqual(receipt['cargo']['A'], dict(state='quarantined', location='zone:S'))
        self.assertEqual(receipt['differences']['quality:A']['acknowledgement']['receiver'],
                         'receiver-1')
        # Damaged A remains isolated even though the receipt is signed ...
        self.assertEqual(self.available_ids(), ['C'])
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])
        # ... while the original departure witness and its R destination are preserved.
        release = self.terminal.visit_status('V1')['visit']['early_release']
        self.assertEqual(release['cargo']['A'], dict(state='accepted', location='zone:R'))
        self.assertEqual([e['cargo_id'] for e in release['relocations']], ['A'])
        self.assertEqual(release['relocations'][0]['from_zone'], 'R')

    # ------------------------------------------------------------------ blockers

    def open_single_pallet_visit(self, visit_id='V1', cargo=None, seal=('S', 'S')):
        booking = self.terminal.reserve('D1', self.load, Window(at(0), at(60)))
        self.terminal.arrive(booking.id, at(0))
        self.do('open_visit', reservation_id=booking.id, visit_id=visit_id,
                vehicle_id='TRUCK-' + visit_id, driver_id='DRIVER-' + visit_id,
                expected_seal=seal[0], observed_seal=seal[1], profile=self.profile,
                cargo=cargo or [Cargo(visit_id + '-A', 1000, 4000)], at=at(0))
        return booking

    def test_early_depart_blocked_by_uncounted_manifest_line(self):
        booking = self.open_single_pallet_visit()
        with self.assertRaises(Rejected) as caught:
            self.terminal.perform('early_depart', 'early-blocked-count',
                                  visit_id='V1', witness='OFFICER-ZHOU',
                                  evidence='officer submits clearance witness', at=at(2))
        self.assertIn('early_release_manifest_item_uncounted', caught.exception.issues)
        # The rejected release leaves the original appointment occupying the dock ...
        self.assertEqual(self.terminal.get(booking.id).status, Status.OCCUPIED)
        visit = self.terminal.visit_status('V1')['visit']
        self.assertEqual(visit['state'], 'working')
        self.assertIsNone(visit['early_release'])

        # ... and the same request ID is reusable after the manifest is completed.
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='counted now', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='V1-A', movement_id='M1',
                destination='R', unit_id='F1', operator_id='O1', at=at(2))
        self.do('finish_unload', movement_id='M1', evidence='landed', at=at(3))
        self.do('inspect_cargo', visit_id='V1', item_id='V1-A', passed=True,
                observation='accepted', at=at(4))
        result = self.terminal.perform('early_depart', 'early-blocked-count',
                                       visit_id='V1', witness='OFFICER-ZHOU',
                                       evidence='officer submits clearance witness', at=at(5))
        self.assertEqual(result['release']['cargo']['V1-A']['location'], 'zone:R')
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)

    def test_early_depart_blocked_when_retained_cargo_stays_on_vehicle(self):
        booking = self.open_single_pallet_visit()
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='seen', at=at(1))
        self.do('retain', visit_id='V1', item_id='V1-A', reason='receiver rejects delivery', at=at(2))
        with self.assertRaises(Rejected) as caught:
            self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                     evidence='clearance claimed', at=at(3))
        self.assertIn('early_release_vehicle_not_empty', caught.exception.issues)
        self.assertEqual(self.terminal.get(booking.id).status, Status.OCCUPIED)
        self.assertIsNone(self.terminal.visit_status('V1')['visit']['early_release'])

        # The truck that does not choose early release still uses the original
        # sign -> clear bay -> depart order, with the retained pallet on board.
        self.do('acknowledge', visit_id='V1', difference='retained:V1-A',
                driver_id='DRIVER-V1', receiver_id='receiver-1',
                explanation='joint hold decision', at=at(4))
        receipt = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                          receiver_id='receiver-1', at=at(5))
        self.assertEqual(receipt['cargo']['V1-A'], dict(state='retained', location='vehicle'))
        self.do('clear_bay', visit_id='V1', witness='marshal-wang',
                evidence='vehicle leaves with retained pallet', at=at(6))
        departure = self.do('depart', visit_id='V1', at=at(7))
        self.assertEqual(departure['reservation']['status'], Status.COMPLETED)
        self.assertEqual(self.terminal.zone_status('R')['physical'], [])

    def test_early_depart_blocked_by_paused_unresolved_lift(self):
        booking = self.open_single_pallet_visit()
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='seen', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='V1-A', movement_id='M1',
                destination='R', unit_id='F1', operator_id='O1', at=at(2))
        self.do('pause_unload', movement_id='M1', reason='hydraulic warning', at=at(3))
        with self.assertRaises(Rejected) as caught:
            self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                     evidence='officer claims bay clear', at=at(4))
        self.assertIn('early_release_unresolved_lift', caught.exception.issues)
        # Existing lift, floor claim and handling lease all remain usable.
        self.assertEqual(self.terminal.get(booking.id).status, Status.OCCUPIED)
        self.assertEqual(self.terminal.handling_status()['M1'],
                         dict(unit='F1', operator='O1'))
        self.assertEqual(self.terminal.zone_status('R')['incoming'], ['V1-A'])
        self.assertEqual(self.terminal.visit_status('V1')['movements'][0]['state'], 'paused')

        self.do('finish_unload', movement_id='M1', evidence='load secured and landed', at=at(5))
        self.assertEqual(self.terminal.zone_status('R')['physical'], ['V1-A'])
        self.assertEqual(self.terminal.handling_status(), {})
        self.do('inspect_cargo', visit_id='V1', item_id='V1-A', passed=True,
                observation='accepted', at=at(6))
        result = self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                         evidence='all lifts resolved; bay witnessed clear', at=at(7))
        self.assertEqual(result['release']['cargo']['V1-A']['state'], 'accepted')
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)

    def test_early_depart_requires_station_witness_other_than_driver(self):
        self.open_single_pallet_visit()
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='seen', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='V1-A', movement_id='M1',
                destination='R', unit_id='F1', operator_id='O1', at=at(2))
        self.do('finish_unload', movement_id='M1', evidence='landed', at=at(3))
        self.do('inspect_cargo', visit_id='V1', item_id='V1-A', passed=True,
                observation='accepted', at=at(4))
        with self.assertRaises(Rejected) as caught:
            self.do('early_depart', visit_id='V1', witness='DRIVER-V1',
                    evidence='driver self-witness', at=at(5))
        self.assertIn('early_release_requires_terminal_witness', caught.exception.issues)
        with self.assertRaises(ValueError):
            self.do('early_depart', visit_id='V1', witness='   ',
                    evidence='blank witness', at=at(5))
        self.assertEqual(self.terminal.visit_status('V1')['visit']['state'], 'working')
        self.assertIsNone(self.terminal.visit_status('V1')['visit']['early_release'])

    def test_relocate_handover_guard_and_floor_rules(self):
        booking = self.open_single_pallet_visit()
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='seen', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='V1-A', movement_id='M1',
                destination='R', unit_id='F1', operator_id='O1', at=at(2))
        self.do('finish_unload', movement_id='M1', evidence='landed', at=at(3))
        self.do('inspect_cargo', visit_id='V1', item_id='V1-A', passed=True,
                observation='accepted', at=at(4))
        # The chained move is only available after an early release is pending.
        with self.assertRaises(Rejected) as caught:
            self.do('relocate_handover', visit_id='V1', item_id='V1-A', destination='S',
                    witness='KEEPER-LIN', evidence='move before release', at=at(5))
        self.assertIn('handover_relocation_requires_pending_early_release', caught.exception.issues)

        self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                evidence='witnessed departure', at=at(6))
        # A second release under a new request id is refused; only the original
        # request id replays the successful release.
        with self.assertRaises(Rejected) as caught:
            self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                    evidence='second release attempt', at=at(6))
        self.assertIn('early_release_requires_open_visit', caught.exception.issues)
        # Plain relocation cannot bypass the append-only custody chain.
        with self.assertRaises(Rejected) as caught:
            self.do('relocate', visit_id='V1', item_id='V1-A', destination='S',
                    evidence='plain move without chain link', at=at(7))
        self.assertIn('pending_handover_move_uses_relocate_handover', caught.exception.issues)

        # Closed destination is enforced by the existing Floor rules and leaves
        # the chain empty and the pallet at R.
        self.do('close_zone', zone_id='S', reason='S closed for maintenance')
        with self.assertRaises(ValueError) as caught:
            self.do('relocate_handover', visit_id='V1', item_id='V1-A', destination='S',
                    witness='KEEPER-LIN', evidence='move into closed S', at=at(8))
        self.assertIn('storage zone is closed', str(caught.exception))
        visit = self.terminal.visit_status('V1')['visit']
        self.assertEqual(visit['early_release']['relocations'], [])
        self.assertEqual(self.terminal.visit_status('V1')['cargo'][0]['location'], 'zone:R')
        self.assertEqual(self.terminal.zone_status('R')['physical'], ['V1-A'])

        # Same-zone "move" is not a custody handover.
        self.do('reopen_zone', zone_id='S', evidence='maintenance finished')
        with self.assertRaises(Rejected) as caught:
            self.do('relocate_handover', visit_id='V1', item_id='V1-A', destination='R',
                    witness='KEEPER-LIN', evidence='same zone', at=at(9))
        self.assertIn('relocation_requires_different_zone', caught.exception.issues)

        moved = self.do('relocate_handover', visit_id='V1', item_id='V1-A', destination='S',
                        witness='KEEPER-LIN', evidence='witnessed R to S', at=at(10))
        self.assertEqual(moved['relocation'], dict(
            cargo_id='V1-A', from_zone='R', to_zone='S', witness='KEEPER-LIN',
            evidence='witnessed R to S', at=at(10)))
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['V1-A'])
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)

    def test_early_release_alias_command_shares_handler_and_replay(self):
        self.open_single_pallet_visit()
        self.do('scan', visit_id='V1', item_id='V1-A', evidence='seen', at=at(1))
        self.do('start_unload', visit_id='V1', item_id='V1-A', movement_id='M1',
                destination='S', unit_id='F1', operator_id='O1', at=at(2))
        self.do('finish_unload', movement_id='M1', evidence='landed in S', at=at(3))
        args = dict(visit_id='V1', witness='OFFICER-ZHOU', evidence='alias path', at=at(4))
        first = self.terminal.perform('early_release', 'alias-release-1', **args)
        self.assertEqual(first['release']['kind'], 'witnessed_early_departure')
        again = self.terminal.perform('early_release', 'alias-release-1', **args)
        self.assertEqual(again, first)
        self.assertEqual(self.terminal.visit_status('V1')['visit']['state'], 'early_departed')

    def test_early_depart_accepts_landed_and_shortage_lines_together(self):
        booking = self.terminal.reserve('D1', self.load, Window(at(0), at(60)))
        self.terminal.arrive(booking.id, at(0))
        self.do('open_visit', reservation_id=booking.id, visit_id='V1',
                vehicle_id='TRUCK-1', driver_id='DRIVER-V1', expected_seal='S',
                observed_seal='S', profile=self.profile,
                cargo=[Cargo('A', 1000, 4000), Cargo('MISSING', 500, 6000)], at=at(0))
        self.do('scan', visit_id='V1', item_id='A', evidence='A seen', at=at(1))
        self.do('shortage', visit_id='V1', item_id='MISSING',
                evidence='joint count confirms MISSING absent', at=at(2))
        self.do('start_unload', visit_id='V1', item_id='A', movement_id='M-A',
                destination='R', unit_id='F1', operator_id='O1', at=at(3))
        self.do('finish_unload', movement_id='M-A', evidence='A landed', at=at(4))
        self.do('inspect_cargo', visit_id='V1', item_id='A', passed=True,
                observation='A accepted', at=at(5))
        result = self.do('early_depart', visit_id='V1', witness='OFFICER-ZHOU',
                         evidence='all lines landed or recorded shortage', at=at(6))
        self.assertEqual(result['release']['cargo'], {
            'A': dict(state='accepted', location='zone:R'),
            'MISSING': dict(state='shortage', location='not_observed'),
        })
        self.assertEqual(self.available_ids(), [])
        # The shortage difference still needs the two-party confirmation before sign.
        with self.assertRaises(ValueError):
            self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                    receiver_id='receiver-1', at=at(7))
        self.do('acknowledge', visit_id='V1', difference='shortage:MISSING',
                driver_id='DRIVER-V1', receiver_id='receiver-1',
                explanation='shortage jointly confirmed', at=at(8))
        receipt = self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                          receiver_id='receiver-1', at=at(9))
        self.assertEqual(receipt['cargo']['MISSING'],
                         dict(state='shortage', location='not_observed'))
        self.assertEqual(receipt['cargo']['A'], dict(state='accepted', location='zone:R'))
        self.assertEqual(self.available_ids(), ['A'])


if __name__ == '__main__':
    unittest.main()
