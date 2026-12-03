"""Partial receipt of one original pallet into two numbered groups.

These tests drive the public surface exactly as the station uses it:
``Terminal.perform`` acceptance commands, the ``visit_status`` /
``zone_status`` / ``available_cargo`` queries, and the real lift entries
(``start_unload`` / ``finish_unload`` / ``return_unload``). They verify that
the driver's signed responsibility record and the warehouse's physical pallet
ledger stay independently consistent through both organizations of the
single spare-pallet decision.
"""

from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Status, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
ZONE = 'recv'
PARENT = 'PALLET-1'
GOOD = 'PG-GOOD-600'
BAD = 'PG-BAD-400'
NEXT = 'NEXT-500'
LOAD = Envelope(10, 3, 4, 10000)
PROFILE = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class PartialReceiptTests(unittest.TestCase):
    def setUp(self):
        self.seq = 0
        # The exact input set from the specification: receiving zone limited to
        # 2000 kg and two pallet spaces, holding only the 1000 kg damaged pallet.
        self.terminal = Terminal(
            [Dock('east', LOAD, {'restraint'})],
            [Zone(ZONE, 2000, 2)],
            [MobileUnit('F1', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(180)))])
        self.terminal.record_inspection(
            Inspection('east', 'restraint', Window(at(0), at(180)), True))
        self.terminal.perform('inspect_mobile', 'mobile-check', unit_id='F1',
                               at=at(0), expires=at(180), passed=True,
                               evidence='daily physical check')

    def do(self, action, **arguments):
        self.seq += 1
        return self.terminal.perform(action, f'r{self.seq}', **arguments)

    # -- scenario builders -------------------------------------------------

    def land_first_pallet(self, cargo_id=PARENT, mass=1000, visit='V1',
                           vehicle='TRUCK-1', driver='DRIVER-V1',
                           window_start=0, window_end=15):
        booking = self.terminal.reserve(
            'east', LOAD, Window(at(window_start), at(window_end)))
        self.terminal.arrive(booking.id, at(window_start))
        self.do('open_visit', reservation_id=booking.id, visit_id=visit,
                vehicle_id=vehicle, driver_id=driver,
                expected_seal='SEAL-1', observed_seal='SEAL-1',
                profile=PROFILE, cargo=[Cargo(cargo_id, mass, 4000)],
                at=at(window_start))
        self.do('scan', visit_id=visit, item_id=cargo_id,
                evidence='number checked on vehicle', at=at(window_start + 1))
        self.do('start_unload', visit_id=visit, item_id=cargo_id,
                movement_id='M1', destination=ZONE, unit_id='F1',
                operator_id='O1', at=at(window_start + 2))
        self.do('finish_unload', movement_id='M1',
                evidence='pallet landed and forks clear', at=at(window_start + 3))
        return booking

    def report_partial(self, request_id=None, minute=4, good=GOOD,
                        good_mass=600, bad=BAD, bad_mass=400, **overrides):
        arguments = dict(
            visit_id='V1', item_id=PARENT, good_id=good, good_mass_kg=good_mass,
            quarantine_id=bad, quarantine_mass_kg=bad_mass,
            evidence='driver and receiver jointly counted 600 good kg and '
                     '400 damaged kg at the bottom layer',
            at=at(minute))
        arguments.update(overrides)
        return self.terminal.perform(
            'partial_accept', request_id or f'partial-{self.seq + 1}', **arguments)

    def acknowledge_bad(self, minute=6, difference=None):
        return self.do('acknowledge', visit_id='V1',
                       difference=difference or f'quality:{BAD}',
                       driver_id='DRIVER-V1', receiver_id='receiver',
                       explanation='driver jointly confirms the 400 kg bottom damage',
                       at=at(minute))

    def sign_first(self, minute=7):
        return self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                       receiver_id='receiver', at=at(minute))

    def clear_and_depart_first(self, clear_minute=8, depart_minute=9):
        self.do('clear_bay', visit_id='V1', witness='marshal',
                evidence='forks out, walkway clear, restraint released',
                at=at(clear_minute))
        return self.do('depart', visit_id='V1', at=at(depart_minute))

    def open_second_vehicle(self, minute=20, cargo_id=NEXT, mass=500,
                            visit='V2', vehicle='TRUCK-2', driver='DRIVER-V2'):
        booking = self.terminal.reserve('east', LOAD, Window(at(minute), at(120)))
        self.terminal.arrive(booking.id, at(minute))
        self.do('open_visit', reservation_id=booking.id, visit_id=visit,
                vehicle_id=vehicle, driver_id=driver,
                expected_seal='SEAL-2', observed_seal='SEAL-2',
                profile=PROFILE, cargo=[Cargo(cargo_id, mass, 4000)], at=at(minute))
        self.do('scan', visit_id=visit, item_id=cargo_id,
                evidence='second truck manifest number checked', at=at(minute + 1))
        return booking

    def start_next_lift(self, minute=22, movement='M-NEXT'):
        return self.do('start_unload', visit_id='V2', item_id=NEXT,
                       movement_id=movement, destination=ZONE, unit_id='F1',
                       operator_id='O1', at=at(minute))

    # -- the specification's first rejection-and-correction sequence -------

    def test_mass_mismatch_rejection_keeps_full_pallet_and_creates_nothing(self):
        self.land_first_pallet()
        with self.assertRaises(Rejected) as caught:
            self.terminal.perform(
                'partial_accept', 'partial-try', visit_id='V1', item_id=PARENT,
                good_id='GOOD-600', good_mass_kg=600,
                quarantine_id='BAD-450', quarantine_mass_kg=450,
                evidence='first count report that does not reconcile', at=at(4))
        self.assertEqual(caught.exception.issues[0], 'partial_group_mass_sum_mismatch')

        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['incoming'], [])
        self.assertEqual((zone['mass_used_kg'], zone['mass_committed_kg'],
                          zone['spaces_committed']), (1000, 1000, 1))

        status = self.terminal.visit_status('V1')
        self.assertEqual([row['cargo']['id'] for row in status['cargo']], [PARENT])
        self.assertEqual(status['visit']['discrepancies'], {})
        self.assertEqual(status['partials'], [])
        self.assertEqual(self.terminal.partial_status(), [])
        self.assertEqual(self.terminal.available_cargo(ZONE), [])

        # The same request ID is still available for the corrected 600/400 report.
        result = self.terminal.perform(
            'partial_accept', 'partial-try', visit_id='V1', item_id=PARENT,
            good_id=GOOD, good_mass_kg=600, quarantine_id=BAD, quarantine_mass_kg=400,
            evidence='corrected joint count reconciles to the 1000 kg pallet', at=at(4))
        self.assertEqual(result['partial']['parent_id'], PARENT)
        # No split yet: the original pallet still occupies its one library space.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['mass_used_kg'], 1000)
        self.assertEqual(zone['spaces_committed'], 1)

    def test_group_numbers_cannot_reuse_station_ids_and_masses_must_be_positive(self):
        self.land_first_pallet()
        # Reusing an existing movement number and an existing cargo number.
        for good_id, bad_id, rid in (
                ('M1', BAD, 'p-dup-move'),
                (PARENT, BAD, 'p-dup-cargo'),
                ('SAME', 'SAME', 'p-same-id')):
            with self.assertRaises(Rejected):
                self.terminal.perform(
                    'partial_accept', rid, visit_id='V1', item_id=PARENT,
                    good_id=good_id, good_mass_kg=600,
                    quarantine_id=bad_id, quarantine_mass_kg=400,
                    evidence='id reuse attempt', at=at(4))
        # Masses must be strict positive integers (booleans and floats rejected).
        with self.assertRaises(ValueError):
            self.terminal.perform('partial_accept', 'p-zero', visit_id='V1',
                                  item_id=PARENT, good_id='G-ZERO', good_mass_kg=0,
                                  quarantine_id=BAD, quarantine_mass_kg=400,
                                  evidence='zero mass', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('partial_accept', 'p-float', visit_id='V1',
                                  item_id=PARENT, good_id='G-FLOAT', good_mass_kg=600.0,
                                  quarantine_id=BAD, quarantine_mass_kg=400,
                                  evidence='float mass', at=at(4))
        # Every rejected write left the original pallet and ledgers untouched.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(self.terminal.visit_status('V1')['visit']['discrepancies'], {})
        self.assertEqual(self.terminal.partial_status('V1'), [])
        # The valid report then goes through.
        self.report_partial(request_id='p-valid')
        self.assertEqual(len(self.terminal.partial_status('V1')), 1)

    def test_partial_report_records_groups_and_blocks_whole_pallet_reacceptance(self):
        self.land_first_pallet()
        result = self.report_partial()
        record = result['partial']
        self.assertEqual([g['id'] for g in record['groups']], [GOOD, BAD])
        self.assertEqual([g['mass_kg'] for g in record['groups']], [600, 400])
        self.assertEqual([g['conclusion'] for g in record['groups']],
                         ['accepted', 'quarantined'])
        self.assertTrue(all(g['parent_id'] == PARENT for g in record['groups']))
        self.assertIsNone(record['split'])

        rows = {row['cargo']['id']: row
                for row in self.terminal.visit_status('V1')['cargo']}
        self.assertEqual(rows[PARENT]['state'], 'partial_received')
        self.assertEqual(rows[PARENT]['parent_id'], None)
        self.assertEqual(rows[GOOD]['state'], 'accepted')
        self.assertEqual(rows[GOOD]['condition'], 'accepted')
        self.assertEqual(rows[GOOD]['parent_id'], PARENT)
        self.assertEqual(rows[BAD]['state'], 'quarantined')
        self.assertEqual(rows[BAD]['condition'], 'held')
        self.assertEqual(rows[BAD]['parent_id'], PARENT)
        # Query snapshots expose groups as plain lists with full lineage.
        visit_partial = self.terminal.visit_status('V1')['visit']['partials'][PARENT]
        self.assertIsInstance(visit_partial['groups'], list)
        self.assertEqual([g['id'] for g in visit_partial['groups']], [GOOD, BAD])
        self.assertEqual(visit_partial['groups'][0]['mass_kg'], 600)

        # While shared, the physical ledger still counts one 1000 kg pallet.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['mass_used_kg'], 1000)
        self.assertEqual(zone['spaces_committed'], 1)
        # The good group cannot be allocated until it can be taken independently.
        self.assertEqual(self.terminal.available_cargo(ZONE), [])

        # The original pallet number can no longer be used for whole-pallet
        # acceptance to turn the damaged group into accepted goods.
        with self.assertRaises(Rejected):
            self.do('inspect_cargo', visit_id='V1', item_id=PARENT, passed=True,
                    observation='attempt to accept the whole original pallet', at=at(5))
        rows = {row['cargo']['id']: row
                for row in self.terminal.visit_status('V1')['cargo']}
        self.assertEqual(rows[PARENT]['state'], 'partial_received')
        self.assertEqual(rows[GOOD]['state'], 'accepted')
        self.assertEqual(rows[BAD]['state'], 'quarantined')
        self.assertEqual(self.terminal.available_cargo(ZONE), [])

        # The original pallet is not a third allocatable cargo and cannot be
        # partially receipted a second time.
        with self.assertRaises(Rejected):
            self.report_partial(request_id='partial-again', good='G2', good_mass=1,
                                bad='B2', bad_mass=999, minute=6)
        self.assertEqual([row['cargo']['id']
                          for row in self.terminal.available_cargo()], [])

    # -- the driver/receiver responsibility flow ---------------------------

    def test_sign_fails_without_joint_confirmation_and_receipt_keeps_lineage(self):
        booking = self.land_first_pallet()
        self.report_partial()

        # Missing the joint confirmation of the 400 kg isolated group blocks sign.
        with self.assertRaises(ValueError):
            self.sign_first(minute=5)
        status = self.terminal.visit_status('V1')
        self.assertEqual(status['visit']['state'], 'working')
        self.assertEqual(status['visit']['handovers'], [])

        acknowledgement = self.acknowledge_bad(minute=6)
        self.assertEqual(acknowledgement['acknowledgement']['driver'], 'DRIVER-V1')
        self.assertEqual(acknowledgement['acknowledgement']['receiver'], 'receiver')

        receipt = self.sign_first(minute=7)
        self.assertEqual(len(receipt['partial_receipts']), 1)
        record = receipt['partial_receipts'][0]
        self.assertEqual(record['parent_id'], PARENT)
        self.assertIsNone(record['split'])  # signed while the groups share the pallet
        groups = {g['id']: g for g in record['groups']}
        self.assertEqual(groups[GOOD]['mass_kg'], 600)
        self.assertEqual(groups[GOOD]['conclusion'], 'accepted')
        self.assertEqual(groups[BAD]['mass_kg'], 400)
        self.assertEqual(groups[BAD]['conclusion'], 'quarantined')
        self.assertEqual(groups[BAD]['parent_id'], PARENT)
        self.assertIsNotNone(
            receipt['differences'][f'quality:{BAD}']['acknowledgement'])
        self.assertEqual(receipt['cargo'][GOOD],
                         dict(state='accepted', location=f'zone:{ZONE}'))
        self.assertEqual(receipt['cargo'][BAD]['state'], 'quarantined')
        self.assertEqual(receipt['cargo'][PARENT]['state'], 'partial_received')

        departure = self.clear_and_depart_first(8, 9)
        credential = departure['receipt']
        self.assertEqual(credential['number'], 1)
        self.assertIsNone(credential['partial_receipts'][0]['split'])
        self.assertEqual({g['id'] for g in credential['partial_receipts'][0]['groups']},
                         {GOOD, BAD})

        # Responsibility is signed; physical occupancy is still the one shared pallet.
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)
        self.assertEqual(self.terminal.available_cargo(ZONE), [])
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual((zone['mass_used_kg'], zone['spaces_committed']), (1000, 1))

    # -- route A: split witnessed before sign, the spare space goes to groups

    def test_route_a_pre_sign_split_makes_good_group_allocatable_and_blocks_next_lift(self):
        booking1 = self.land_first_pallet()
        self.report_partial(minute=4)
        split = self.do('confirm_split', visit_id='V1', item_id=PARENT,
                        witness='yard-witness',
                        evidence='witnessed: good group and isolated group now sit '
                                 'on separate pallets in the receiving zone',
                        at=at(5))
        self.assertEqual(split['partial']['split']['witness'], 'yard-witness')
        self.assertEqual(split['partial']['split']['pallet_spaces'], 2)

        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [GOOD, BAD])
        self.assertEqual(zone['incoming'], [])
        self.assertEqual(zone['mass_used_kg'], 1000)
        self.assertEqual(zone['spaces_committed'], 2)
        allocatable = self.terminal.available_cargo(ZONE)
        self.assertEqual([row['cargo']['id'] for row in allocatable], [GOOD])
        self.assertEqual(allocatable[0]['cargo']['mass_kg'], 600)

        # The sign-time credential records that the split already had a witness.
        self.acknowledge_bad(minute=6)
        receipt = self.sign_first(minute=7)
        self.assertIsNotNone(receipt['partial_receipts'][0]['split'])
        self.assertEqual(receipt['partial_receipts'][0]['split']['witness'],
                         'yard-witness')
        departure = self.clear_and_depart_first(8, 9)
        self.assertTrue(departure['receipt']['partial_receipts'][0]['split'])
        self.assertEqual([row['cargo']['id']
                          for row in self.terminal.available_cargo(ZONE)], [GOOD])

        # The next vehicle requests one 500 kg ordinary pallet into this zone.
        booking2 = self.open_second_vehicle(minute=20)
        self.assertEqual(self.terminal.get(booking1.id).status, Status.COMPLETED)
        with self.assertRaises(ValueError) as caught:
            self.start_next_lift(minute=22)
        self.assertIn('storage pallet capacity exceeded', str(caught.exception))

        # The rejected lift left no claim, lease or movement; both spaces are
        # physical receipts of the first vehicle's two groups.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [GOOD, BAD])
        self.assertEqual(zone['incoming'], [])
        self.assertEqual(zone['mass_committed_kg'], 1000)
        self.assertEqual(zone['spaces_committed'], 2)
        self.assertEqual(self.terminal.handling_status(), {})
        v2 = self.terminal.visit_status('V2')
        self.assertEqual([row['cargo']['id'] for row in v2['cargo']], [NEXT])
        self.assertEqual(v2['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(v2['movements'], [])
        self.assertEqual(self.terminal.get(booking2.id).status, Status.OCCUPIED)

    # -- route B: sign as one shared pallet, the spare space goes to next lift

    def test_route_b_shared_sign_grants_next_lift_real_claim_but_withholds_good_group(self):
        self.land_first_pallet()
        self.report_partial()
        self.acknowledge_bad(minute=6)
        receipt = self.sign_first(minute=7)
        self.assertIsNone(receipt['partial_receipts'][0]['split'])
        self.clear_and_depart_first(8, 9)

        self.assertEqual(self.terminal.available_cargo(ZONE), [])
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['spaces_committed'], 1)

        booking2 = self.open_second_vehicle(minute=20)
        movement = self.start_next_lift(minute=22)
        self.assertEqual(movement['movement']['state'], 'lifting')

        # The next lift holds a real destination pre-claim on the last space.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['incoming'], [NEXT])
        self.assertEqual(zone['mass_used_kg'], 1000)
        self.assertEqual(zone['mass_committed_kg'], 1500)
        self.assertEqual(zone['spaces_committed'], 2)
        self.assertEqual(set(self.terminal.handling_status()), {'M-NEXT'})
        # The 600 kg group is still not independently allocatable.
        self.assertEqual(self.terminal.available_cargo(ZONE), [])
        self.assertEqual(self.terminal.visit_status('V2')['cargo'][0]['state'],
                         'in_motion')
        self.assertEqual(self.terminal.get(booking2.id).status, Status.OCCUPIED)

    # -- the deferred split acceptance, including claim/return recovery ------

    def test_deferred_split_blocked_by_incoming_claim_then_succeeds_after_return(self):
        booking1 = self.land_first_pallet()
        self.report_partial(minute=4)
        self.acknowledge_bad(minute=5)
        self.sign_first(minute=6)
        departure = self.clear_and_depart_first(clear_minute=7, depart_minute=8)
        self.assertIsNone(departure['receipt']['partial_receipts'][0]['split'])
        # The stored handover history keeps the same sign-time snapshot.
        history_receipt = self.terminal.visit_status('V1')['visit']['handovers'][-1]
        self.assertIsNone(history_receipt['partial_receipts'][0]['split'])

        # Fact recorded: previous vehicle gone, two groups still on one bottom pallet.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(self.terminal.partial_status('V1')[0]['split'], None)

        # Another vehicle successfully lifts and pre-claims the last empty space.
        booking2 = self.open_second_vehicle(minute=20)
        self.start_next_lift(minute=22)
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual((zone['physical'], zone['incoming']), ([PARENT], [NEXT]))
        self.assertEqual(zone['spaces_committed'], 2)
        self.assertEqual(zone['mass_committed_kg'], 1500)

        # Retroactive split report must fail against the same capacity ledger.
        with self.assertRaises(ValueError) as caught:
            self.terminal.perform(
                'confirm_split', 'split-late', visit_id='V1', item_id=PARENT,
                witness='yard-witness',
                evidence='late witness report while the next lift is incoming',
                at=at(23))
        self.assertIn('storage pallet capacity exceeded', str(caught.exception))

        # One physical pallet and one incoming pallet remain; lineage and the
        # isolation conclusion survive the rejected write.
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual((zone['physical'], zone['incoming']), ([PARENT], [NEXT]))
        self.assertEqual(zone['spaces_committed'], 2)
        record = self.terminal.partial_status('V1')[0]
        self.assertIsNone(record['split'])
        groups = {g['id']: g for g in record['groups']}
        self.assertEqual(groups[GOOD]['mass_kg'], 600)
        self.assertEqual(groups[GOOD]['conclusion'], 'accepted')
        self.assertEqual(groups[BAD]['mass_kg'], 400)
        self.assertEqual(groups[BAD]['conclusion'], 'quarantined')
        rows = {row['cargo']['id']: row
                for row in self.terminal.visit_status('V1')['cargo']}
        self.assertEqual(rows[GOOD]['state'], 'accepted')
        self.assertEqual(rows[BAD]['state'], 'quarantined')
        self.assertEqual(self.terminal.handling_status().keys(), {'M-NEXT'})

        # The later lift is safely returned to its own vehicle through the
        # original return entry, releasing the destination pre-claim.
        returned = self.do('return_unload', movement_id='M-NEXT',
                           evidence='500 kg pallet safely returned to its marked '
                                    'vehicle position', at=at(24))
        self.assertEqual(returned['state'], 'on_vehicle')
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['incoming'], [])
        self.assertEqual(zone['physical'], [PARENT])
        self.assertEqual(zone['mass_committed_kg'], 1000)
        self.assertEqual(zone['spaces_committed'], 1)
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.visit_status('V2')['cargo'][0]['location'],
                         'vehicle')

        # A valid witness now completes the deferred split (same request id as
        # the rejected attempt is available for the corrected write).
        split = self.terminal.perform(
            'confirm_split', 'split-late', visit_id='V1', item_id=PARENT,
            witness='yard-witness',
            evidence='valid on-site witness: two pallets, both counted in recv',
            at=at(25))
        self.assertEqual(split['partial']['split']['witness'], 'yard-witness')
        self.assertEqual(split['partial']['split']['zone'], ZONE)

        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], [GOOD, BAD])
        self.assertEqual(zone['incoming'], [])
        self.assertEqual((zone['mass_used_kg'], zone['mass_committed_kg'],
                          zone['spaces_committed']), (1000, 1000, 2))
        allocatable = self.terminal.available_cargo(ZONE)
        self.assertEqual([row['cargo']['id'] for row in allocatable], [GOOD])
        self.assertEqual(allocatable[0]['cargo']['mass_kg'], 600)

        # The first vehicle's departure credential still shows the shared-pallet
        # state at signing; the current partial record shows the later split.
        status_v1 = self.terminal.visit_status('V1')
        self.assertEqual(status_v1['visit']['state'], 'departed')
        credential_record = status_v1['visit']['handovers'][-1]['partial_receipts'][0]
        self.assertIsNone(credential_record['split'])
        credential_groups = {g['id']: g for g in credential_record['groups']}
        self.assertEqual(credential_groups[GOOD]['mass_kg'], 600)
        self.assertEqual(credential_groups[GOOD]['conclusion'], 'accepted')
        self.assertEqual(credential_groups[BAD]['mass_kg'], 400)
        self.assertEqual(credential_groups[BAD]['conclusion'], 'quarantined')
        self.assertEqual(credential_groups[BAD]['parent_id'], PARENT)
        self.assertEqual(status_v1['partials'][0]['split']['witness'], 'yard-witness')

        # The completed reservation is closed and cannot be opened again.
        self.assertEqual(self.terminal.get(booking1.id).status, Status.COMPLETED)
        with self.assertRaises(Rejected):
            self.terminal.arrive(booking1.id, at(26))
        with self.assertRaises(Rejected):
            self.terminal.complete(booking1.id, at(26))
        with self.assertRaises(ValueError):
            self.do('sign_handover', visit_id='V1', driver_id='DRIVER-V1',
                    receiver_id='receiver', at=at(26))
        # The second vehicle remains at the dock with its cargo back on board.
        self.assertEqual(self.terminal.get(booking2.id).status, Status.OCCUPIED)
        self.assertEqual(self.terminal.visit_status('V2')['cargo'][0]['state'],
                         'on_vehicle')

    # -- witness rules and ordinary-pallet regression ----------------------

    def test_split_requires_valid_terminal_witness_and_happens_once(self):
        self.land_first_pallet()
        self.report_partial()
        with self.assertRaises(ValueError):
            self.do('confirm_split', visit_id='V1', item_id=PARENT, witness='w',
                    evidence='   ', at=at(5))
        with self.assertRaises(Rejected):
            self.do('confirm_split', visit_id='V1', item_id=PARENT,
                    witness='DRIVER-V1', evidence='driver witnesses own split',
                    at=at(5))
        with self.assertRaises(Rejected):
            self.do('confirm_split', visit_id='V1', item_id='MISSING-PALLET',
                    witness='yard-witness', evidence='unknown parent', at=at(5))
        # Rejected witness writes changed nothing.
        self.assertIsNone(self.terminal.partial_status('V1')[0]['split'])
        self.assertEqual(self.terminal.zone_status(ZONE)['physical'], [PARENT])

        self.do('confirm_split', visit_id='V1', item_id=PARENT,
                witness='yard-witness', evidence='valid split witness', at=at(5))
        with self.assertRaises(Rejected):
            self.do('confirm_split', visit_id='V1', item_id=PARENT,
                    witness='yard-witness', evidence='second split attempt', at=at(6))

    def test_ordinary_full_pallet_still_uses_the_original_flow(self):
        booking = self.land_first_pallet(cargo_id='ORD-1', mass=1000)
        self.do('inspect_cargo', visit_id='V1', item_id='ORD-1', passed=True,
                observation='ordinary pallet accepted whole on receipt', at=at(4))
        receipt = self.sign_first(minute=5)
        self.assertEqual(receipt['partial_receipts'], [])
        self.assertEqual(receipt['cargo']['ORD-1'],
                         dict(state='accepted', location=f'zone:{ZONE}'))
        departure = self.clear_and_depart_first(6, 7)
        self.assertEqual(departure['receipt']['cargo']['ORD-1']['state'], 'accepted')
        self.assertEqual(self.terminal.get(booking.id).status, Status.COMPLETED)
        allocatable = self.terminal.available_cargo(ZONE)
        self.assertEqual([row['cargo']['id'] for row in allocatable], ['ORD-1'])
        zone = self.terminal.zone_status(ZONE)
        self.assertEqual(zone['physical'], ['ORD-1'])
        self.assertEqual((zone['mass_used_kg'], zone['spaces_committed']),
                         (1000, 1))

    def test_alias_commands_and_groups_list_shape_drive_the_same_ledger(self):
        self.land_first_pallet()
        report = self.terminal.perform(
            'partial_receipt', 'alias-report', visit_id='V1', item_id=PARENT,
            groups=[
                {'id': 'ALIAS-G', 'mass_kg': 600, 'outcome': 'good'},
                {'id': 'ALIAS-B', 'mass_kg': 400, 'outcome': 'isolated'},
            ],
            evidence='report submitted through the groups-list shape', at=at(4))
        self.assertEqual([g['role'] for g in report['partial']['groups']],
                         ['accepted', 'quarantined'])
        split = self.terminal.perform(
            'split_pallet', 'alias-split', visit_id='V1', pallet_id=PARENT,
            confirmed_by='witness-alias', split_evidence='alias split witness',
            at=at(5))
        self.assertEqual(split['partial']['split']['witness'], 'witness-alias')
        self.assertEqual(self.terminal.zone_status(ZONE)['physical'],
                         ['ALIAS-G', 'ALIAS-B'])
        self.assertEqual([row['cargo']['id']
                          for row in self.terminal.available_cargo(ZONE)], ['ALIAS-G'])


if __name__ == '__main__':
    unittest.main()
