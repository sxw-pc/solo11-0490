from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 3, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class TallyTests(unittest.TestCase):
    """Unlabeled pallets tallied under temporary numbers on one vehicle trip.

    Deck 10000 mm, tare 1000 kg at 5000 mm, supports at 2000 and 8000 mm.
    P sits at 10000 mm and Q at 5000 mm; either may be A (1000 kg) or B
    (2000 kg). D (100 kg at 5000 mm) is identified normally.
    """

    def make_terminal(self, front_limit=4000, rear_limit=4000):
        terminal = Terminal(
            [Dock('east', Envelope(12, 3, 4, 20000), {'restraint'})],
            [Zone('holding', 3000, 2), Zone('overflow', 5000, 5),
             Zone('cramped', 1500, 3), Zone('tiny', 500, 3)],
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 1500, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(600)))])
        terminal.record_inspection(Inspection('east', 'restraint', Window(at(0), at(600)), True))
        terminal.perform('inspect_mobile', 'mobile-check', unit_id='F1', at=at(0),
                         expires=at(600), passed=True, evidence='daily physical check')
        self.profile = VehicleProfile(10000, 1000, 5000, 2000, 8000,
                                      front_limit, rear_limit)
        self.terminal = terminal
        return terminal

    def open_visit(self, cargo=None, tally=True):
        terminal = self.terminal
        cargo = cargo if cargo is not None else [
            Cargo('A', 1000, 4000), Cargo('B', 2000, 4000), Cargo('D', 100, 5000)]
        booking = terminal.reserve('east', Envelope(12, 3, 4, 20000), Window(at(0), at(600)))
        terminal.arrive(booking.id, at(0))
        terminal.perform('open_visit', 'open-1', reservation_id=booking.id, visit_id='V1',
                         vehicle_id='TRUCK-1', driver_id='driver', expected_seal='SEAL',
                         observed_seal='SEAL', profile=self.profile, cargo=cargo, at=at(1))
        terminal.perform('scan', 'scan-d', visit_id='V1', item_id='D',
                         evidence='label legible', at=at(2))
        self.tally_args = dict(
            visit_id='V1', group_id='G1', witness='receiver',
            pallets=[dict(pallet='P', position_mm=10000, candidates=['A', 'B']),
                     dict(pallet='Q', position_mm=5000, candidates=['A', 'B'])],
            at=at(3))
        self.tally_response = (terminal.perform('tally_group', 'tally-1', **self.tally_args)
                               if tally else None)
        return booking

    def lift(self, request, item, movement, zone, minute):
        return self.terminal.perform(
            'start_unload', request, visit_id='V1', item_id=item, movement_id=movement,
            destination=zone, unit_id='F1', operator_id='O1', at=at(minute))

    def land(self, request, movement, minute):
        return self.terminal.perform('finish_unload', request, movement_id=movement,
                                     evidence='pallet placed and forks clear', at=at(minute))

    def test_tally_counts_physical_pallets_against_candidate_lines(self):
        self.make_terminal()
        self.open_visit()
        group = self.tally_response['group']
        self.assertEqual(group['witness'], 'receiver')
        self.assertEqual(len(group['correspondences']), 2)
        self.assertEqual(group['candidates'], {'P': ['A', 'B'], 'Q': ['A', 'B']})
        pallets = {pallet['id']: pallet for pallet in self.tally_response['pallets']}
        self.assertEqual(pallets['P']['position_mm'], 10000)
        self.assertEqual(pallets['P']['state'], 'on_vehicle')
        status = self.terminal.visit_status('V1')
        cargo = {row['cargo']['id']: row for row in status['cargo']}
        # Tallied lines count as physically observed; positions stay on-site values.
        self.assertEqual(cargo['A']['state'], 'tallied')
        self.assertEqual(cargo['B']['state'], 'tallied')
        self.assertEqual(len(status['groups']), 1)
        # The original shortage entry can no longer erase a tallied pallet.
        with self.assertRaises(ValueError):
            self.terminal.perform('shortage', 'short-a', visit_id='V1', item_id='A',
                                  evidence='not found', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('scan', 'rescan-a', visit_id='V1', item_id='A',
                                  evidence='double count', at=at(4))

    def test_support_envelope_covers_every_remaining_correspondence(self):
        self.make_terminal()
        self.open_visit()
        vehicle = self.terminal.visit_status('V1')['vehicle']
        # Worst case is P=B at the rear overhang, not each pallet at its own max
        # (which would need 12650/3 kg and falsely block this 4000 kg truck).
        self.assertEqual(vehicle['rear_kg'], '11150/3')
        self.assertEqual(vehicle['front_kg'], '3650/3')
        self.assertEqual(vehicle['mass_kg'], 4100)
        self.assertEqual(vehicle['issues'], [])
        result = self.lift('lift-d', 'D', 'M-D', 'overflow', 4)
        self.assertEqual(result['remaining_vehicle']['rear_kg'], '11000/3')
        self.assertEqual(result['remaining_vehicle']['front_kg'], '3500/3')
        self.land('land-d', 'M-D', 5)
        self.assertEqual(self.terminal.zone_status('overflow')['physical'], ['D'])

    def test_tighter_rear_limit_rejects_and_leaves_no_claim_or_lease(self):
        self.make_terminal(rear_limit=3500)
        self.open_visit()
        with self.assertRaises(Rejected) as caught:
            self.lift('lift-d', 'D', 'M-D', 'overflow', 4)
        self.assertIn('rear_support_overload', caught.exception.issues)
        self.assertEqual(self.terminal.handling_status(), {})
        zone = self.terminal.zone_status('overflow')
        self.assertEqual(zone['incoming'], [])
        self.assertEqual(zone['mass_committed_kg'], 0)

    def test_zone_commits_group_mass_jointly_not_per_pallet_max(self):
        self.make_terminal()
        self.open_visit()
        self.lift('lift-p', 'P', 'M-P', 'holding', 4)
        self.land('land-p', 'M-P', 5)
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['P'])
        self.assertEqual(zone['mass_committed_kg'], 2000)  # worst case for P alone
        self.assertEqual(zone['mass_confirmed_kg'], 0)     # nothing identified yet
        # Whatever the correspondence, P and Q together always weigh 3000 kg.
        result = self.lift('lift-q', 'Q', 'M-Q', 'holding', 6)
        self.assertEqual(result['remaining_vehicle']['rear_kg'], '550')
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['P'])
        self.assertEqual(zone['incoming'], ['Q'])
        self.assertEqual(zone['mass_committed_kg'], 3000)
        self.land('land-q', 'M-Q', 7)
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['P', 'Q'])
        self.assertEqual(zone['mass_used_kg'], 3000)
        self.assertEqual(zone['mass_confirmed_kg'], 3000)  # joint total is certain
        vehicle = self.terminal.visit_status('V1')['vehicle']
        self.assertEqual(vehicle['mass_kg'], 1100)  # only D remains on board

    def test_zone_refusal_distinguishes_identity_wait_from_real_overload(self):
        self.make_terminal()
        self.open_visit()
        # 1500 kg zone: P fits only if it turns out to be A -> wait for evidence.
        with self.assertRaises(ValueError) as caught:
            self.lift('lift-p-cramped', 'P', 'M-P', 'cramped', 4)
        self.assertIn('unresolved cargo identity', str(caught.exception))
        # 500 kg zone: even the lightest correspondence is too heavy.
        with self.assertRaises(ValueError) as caught:
            self.lift('lift-p-tiny', 'P', 'M-P', 'tiny', 4)
        self.assertIn('storage mass capacity exceeded', str(caught.exception))
        # Failed claims leave the pallet available on the vehicle.
        self.assertEqual(self.terminal.handling_status(), {})
        self.lift('lift-p', 'P', 'M-P', 'holding', 5)
        self.land('land-p', 'M-P', 6)

    def test_identification_narrows_then_unblocks_the_next_lift(self):
        self.make_terminal()
        self.open_visit()
        self.lift('lift-p', 'P', 'M-P', 'holding', 4)
        self.land('land-p', 'M-P', 5)
        # Evidence that would break the one-to-one match is refused as a whole.
        with self.assertRaises(ValueError):
            self.terminal.perform(
                'identify_group', 'identify-1', visit_id='V1', group_id='G1',
                restrictions=[dict(pallet='P', candidates=['A']),
                              dict(pallet='Q', candidates=['A'])],
                evidence='driver recollection', at=at(6))
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['P'])
        self.assertEqual(zone['mass_committed_kg'], 2000)
        status = self.terminal.visit_status('V1')
        self.assertEqual(len(status['groups'][0]['group']['correspondences']), 2)
        # The rejected request ID stays available for the corrected evidence.
        resolved = self.terminal.perform(
            'identify_group', 'identify-1', visit_id='V1', group_id='G1',
            restrictions=[dict(pallet='P', candidates=['A'])],
            evidence='supervisor review: P is A', at=at(7))
        self.assertEqual(resolved['group']['resolved'], {'P': 'A', 'Q': 'B'})
        self.assertEqual(len(resolved['group']['correspondences']), 1)
        # Identification must not redo the lift or the landing.
        status = self.terminal.visit_status('V1')
        self.assertEqual(len(status['movements']), 1)
        self.assertEqual(status['movements'][0]['state'], 'landed')
        cargo = {row['cargo']['id']: row for row in status['cargo']}
        self.assertEqual(cargo['A']['state'], 'on_floor')
        self.assertEqual(cargo['A']['location'], 'zone:holding')
        self.assertEqual(cargo['A']['cargo']['position_mm'], 10000)  # on-site value
        self.assertEqual(cargo['B']['state'], 'on_vehicle')
        self.assertEqual(cargo['B']['cargo']['position_mm'], 5000)
        # The conservative 2000 kg reserved for P is not frozen into the landing:
        # A now holds 1000 kg, so the 3000 kg zone can take Q (=B, 2000 kg).
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['A'])
        self.assertEqual(zone['mass_committed_kg'], 1000)
        self.lift('lift-q', 'Q', 'M-Q', 'holding', 8)
        self.land('land-q', 'M-Q', 9)
        zone = self.terminal.zone_status('holding')
        self.assertEqual(zone['physical'], ['A', 'B'])
        self.assertEqual(zone['mass_used_kg'], 3000)
        self.assertEqual(zone['mass_confirmed_kg'], 3000)
        # P's original lift still traces back to manifest line A.
        status = self.terminal.visit_status('V1')
        self.assertEqual(status['movements'][0]['item_id'], 'P')
        self.assertEqual(status['groups'][0]['group']['resolved'], {'P': 'A', 'Q': 'B'})
        # Named acceptance works once identity is settled.
        self.terminal.perform('inspect_cargo', 'accept-a', visit_id='V1', item_id='A',
                              passed=True, observation='receiving inspection', at=at(10))
        self.terminal.perform('inspect_cargo', 'accept-b', visit_id='V1', item_id='B',
                              passed=True, observation='receiving inspection', at=at(11))
        self.assertEqual(sorted(row['cargo']['id']
                                for row in self.terminal.available_cargo('holding')),
                         ['A', 'B'])
        # Replaying old requests returns the answers given at the time.
        self.assertEqual(self.terminal.perform('tally_group', 'tally-1', **self.tally_args),
                         self.tally_response)
        self.assertEqual(
            self.terminal.perform('identify_group', 'identify-1', visit_id='V1',
                                  group_id='G1',
                                  restrictions=[dict(pallet='P', candidates=['A'])],
                                  evidence='supervisor review: P is A', at=at(7)),
            resolved)
        with self.assertRaises(Rejected):
            self.terminal.perform('identify_group', 'identify-1', visit_id='V1',
                                  group_id='G1',
                                  restrictions=[dict(pallet='P', candidates=['B'])],
                                  evidence='altered', at=at(7))

    def test_unidentified_pallet_keeps_pause_redirect_and_return_flows(self):
        self.make_terminal()
        self.open_visit()
        self.lift('lift-p', 'P', 'M-P', 'holding', 4)
        with self.assertRaises(Rejected) as caught:
            self.lift('lift-q-early', 'Q', 'M-Q', 'holding', 5)
        self.assertIn('another_lift_is_unresolved_on_this_vehicle', caught.exception.issues)
        self.terminal.perform('pause_unload', 'pause-p', movement_id='M-P',
                              reason='route blocked', at=at(5))
        self.terminal.perform('redirect_unload', 'redirect-p', movement_id='M-P',
                              destination='overflow',
                              evidence='alternate place confirmed clear', at=at(6))
        # Safe return is checked against the remaining correspondences.
        self.terminal.perform('return_unload', 'return-p', movement_id='M-P',
                              evidence='pallet back at its marked position', at=at(7))
        status = self.terminal.visit_status('V1')
        pallets = {pallet['id']: pallet for pallet in status['groups'][0]['pallets']}
        self.assertEqual(pallets['P']['state'], 'on_vehicle')
        self.assertEqual(status['movements'][0]['state'], 'returned_to_vehicle')
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.zone_status('overflow')['mass_committed_kg'], 0)
        self.assertEqual(self.terminal.zone_status('holding')['mass_committed_kg'], 0)
        self.lift('lift-p2', 'P', 'M-P2', 'holding', 8)
        self.land('land-p2', 'M-P2', 9)
        self.assertEqual(self.terminal.zone_status('holding')['physical'], ['P'])

    def test_named_acceptance_retention_and_signoff_wait_for_identity(self):
        self.make_terminal()
        self.open_visit()
        with self.assertRaises(ValueError):
            self.terminal.perform('inspect_cargo', 'inspect-a', visit_id='V1', item_id='A',
                                  passed=True, observation='too early', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('retain', 'retain-a', visit_id='V1', item_id='A',
                                  reason='receiver rejects delivery', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('sign_handover', 'sign-1', visit_id='V1',
                                  driver_id='driver', receiver_id='receiver', at=at(4))
        # Lifting a manifest line directly is impossible while it is unidentified.
        with self.assertRaises(Rejected) as caught:
            self.lift('lift-a', 'A', 'M-A', 'holding', 4)
        self.assertIn('cargo_is_not_available_on_vehicle', caught.exception.issues)

    def test_tally_submission_validation(self):
        self.make_terminal()
        cargo = [Cargo('A', 1000, 4000), Cargo('B', 2000, 4000), Cargo('C', 300, 2000),
                 Cargo('D', 100, 5000), Cargo('F', 100, 6000, 'flammable'),
                 Cargo('W', 500, 3000, 'general', 2)]
        self.open_visit(cargo, tally=False)

        def attempt(request, **overrides):
            arguments = dict(visit_id='V1', group_id='G1', witness='receiver',
                             pallets=[dict(pallet='R', position_mm=1000,
                                           candidates=['C'])], at=at(4))
            arguments.update(overrides)
            with self.assertRaises(ValueError):
                self.terminal.perform('tally_group', request, **arguments)

        attempt('tally-driver', witness='driver')  # driver cannot self-witness
        attempt('tally-offdeck', pallets=[dict(pallet='R', position_mm=10001,
                                               candidates=['C'])])
        attempt('tally-scanned', pallets=[dict(pallet='R', position_mm=1000,
                                               candidates=['D'])])
        attempt('tally-hazard', pallets=[dict(pallet='R', position_mm=1000,
                                              candidates=['F'])])
        attempt('tally-spaces', pallets=[dict(pallet='R', position_mm=1000,
                                              candidates=['W'])])
        attempt('tally-unknown', pallets=[dict(pallet='R', position_mm=1000,
                                               candidates=['Z'])])
        attempt('tally-collision', pallets=[dict(pallet='A', position_mm=1000,
                                                 candidates=['C'])])
        attempt('tally-not-one-to-one',
                pallets=[dict(pallet='R', position_mm=1000, candidates=['C']),
                         dict(pallet='S', position_mm=2000, candidates=['C'])])
        # A valid group is accepted; while it is unresolved no second group opens.
        response = self.terminal.perform('tally_group', 'tally-1', **self.tally_args)
        attempt('tally-second', group_id='G2')
        self.assertEqual(self.terminal.perform('tally_group', 'tally-1', **self.tally_args),
                         response)

    def test_equipment_capacity_covers_greatest_possible_mass(self):
        terminal = self.make_terminal()
        terminal.perform('inspect_mobile', 'mobile-f2', unit_id='F2', at=at(0),
                         expires=at(600), passed=True, evidence='daily physical check')
        self.open_visit()
        # P may still be B (2000 kg): the 1500 kg unit cannot take it yet.
        with self.assertRaises(ValueError):
            terminal.perform('start_unload', 'lift-p-f2', visit_id='V1', item_id='P',
                             movement_id='M-P', destination='holding', unit_id='F2',
                             operator_id='O1', at=at(4))
        self.assertEqual(terminal.handling_status(), {})
        self.assertEqual(terminal.zone_status('holding')['incoming'], [])
        self.lift('lift-p', 'P', 'M-P', 'holding', 4)
        self.land('land-p', 'M-P', 5)
        terminal.perform('identify_group', 'identify-1', visit_id='V1', group_id='G1',
                         restrictions=[dict(pallet='Q', candidates=['A'])],
                         evidence='supervisor review: Q is A', at=at(6))
        # Q is certainly A (1000 kg) now, so the light unit may lift it.
        terminal.perform('start_unload', 'lift-q-f2', visit_id='V1', item_id='Q',
                         movement_id='M-Q', destination='holding', unit_id='F2',
                         operator_id='O1', at=at(7))
        self.land('land-q', 'M-Q', 8)
        zone = terminal.zone_status('holding')
        self.assertEqual(sorted(zone['physical']), ['A', 'B'])
        self.assertEqual(zone['mass_used_kg'], 3000)

    def test_identification_may_arrive_mid_lift_without_redoing_it(self):
        terminal = self.make_terminal()
        self.open_visit()
        self.lift('lift-p', 'P', 'M-P', 'holding', 4)
        resolved = terminal.perform(
            'identify_group', 'identify-1', visit_id='V1', group_id='G1',
            restrictions=[dict(pallet='P', candidates=['A'])],
            evidence='label fragment matched in transit', at=at(5))
        self.assertEqual(resolved['group']['resolved'], {'P': 'A', 'Q': 'B'})
        status = terminal.visit_status('V1')
        self.assertEqual(status['movements'][0]['state'], 'lifting')
        zone = terminal.zone_status('holding')
        self.assertEqual(zone['incoming'], ['A'])  # claim now names the manifest line
        self.assertEqual(zone['mass_committed_kg'], 1000)
        self.land('land-p', 'M-P', 6)
        self.assertEqual(terminal.zone_status('holding')['physical'], ['A'])

    def test_identify_submission_validation(self):
        self.make_terminal()
        self.open_visit()
        with self.assertRaises(ValueError):
            self.terminal.perform('identify_group', 'id-widen', visit_id='V1',
                                  group_id='G1',
                                  restrictions=[dict(pallet='P', candidates=['A', 'B', 'C'])],
                                  evidence='widening is not narrowing', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('identify_group', 'id-noop', visit_id='V1',
                                  group_id='G1',
                                  restrictions=[dict(pallet='P', candidates=['A', 'B'])],
                                  evidence='nothing new', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('identify_group', 'id-stray', visit_id='V1',
                                  group_id='G1',
                                  restrictions=[dict(pallet='Z', candidates=['A'])],
                                  evidence='unknown pallet', at=at(4))
        with self.assertRaises(ValueError):
            self.terminal.perform('identify_group', 'id-group', visit_id='V1',
                                  group_id='G9',
                                  restrictions=[dict(pallet='P', candidates=['A'])],
                                  evidence='unknown group', at=at(4))


if __name__ == '__main__':
    unittest.main()
