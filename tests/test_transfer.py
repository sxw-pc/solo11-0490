"""Public-entry-point acceptance tests for direct vehicle-to-vehicle transfers."""

from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Status, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


class TransferTests(unittest.TestCase):
    """A pallet leaves only after the receiving driver confirms its landing.

    The terminal protects the promise by checking the receiving deck's actual
    load each time it is asked, rather than by freezing that deck: unrelated
    unloads stay available until they would make the landing infeasible.
    """

    def setUp(self):
        self.sequence = 0
        self.load = Envelope(10, 3, 4, 10000)
        self.terminal = Terminal(
            [Dock('east', self.load, {'restraint'}), Dock('west', self.load, {'restraint'})],
            [Zone('general', 6000, 5), Zone('overflow', 6000, 5)],
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(120))),
             Operator('O2', {'lift'}, Window(at(0), at(120)))])
        for dock in ('east', 'west'):
            self.terminal.record_inspection(
                Inspection(dock, 'restraint', Window(at(0), at(120)), True))
        for unit in ('F1', 'F2'):
            self.terminal.perform('inspect_mobile', f'check-{unit}', unit_id=unit,
                                  at=at(0), expires=at(120), passed=True,
                                  evidence='daily physical check')
        self.profile = VehicleProfile(10000, 1000, 5000, 2000, 8000, 2500, 4000)

    def do(self, action, **arguments):
        self.sequence += 1
        return self.terminal.perform(action, f't{self.sequence}', **arguments)

    def open(self, visit, dock, cargo, driver, vehicle=None, profile=None, minute=0):
        booking = self.terminal.reserve(dock, self.load, Window(at(0), at(60)))
        self.terminal.arrive(booking.id, at(minute))
        self.do('open_visit', reservation_id=booking.id, visit_id=visit,
                vehicle_id=vehicle or 'TRUCK-' + visit, driver_id=driver,
                expected_seal='S', observed_seal='S',
                profile=profile or self.profile, cargo=cargo, at=at(minute))
        return booking

    def count(self, visit, items, minute=1):
        for item in items:
            self.do('scan', visit_id=visit, item_id=item,
                    evidence='number checked on vehicle', at=at(minute))

    def start(self, **overrides):
        arguments = dict(source_visit_id='E', target_visit_id='W', item_id='A',
                         movement_id='T1', position_mm=10000, source_driver_id='DE',
                         target_driver_id='DW', source_vehicle_id='TRUCK-E',
                         target_vehicle_id='TRUCK-W', unit_id='F1', operator_id='O1',
                         at=at(3))
        arguments.update(overrides)
        return self.do('start_transfer', **arguments)

    def scenario(self):
        self.open('E', 'east', [Cargo('A', 2400, 5000)], 'DE')
        self.open('W', 'west', [Cargo('B', 600, 5000), Cargo('C', 1200, 2000)], 'DW',
                  profile=VehicleProfile(10000, 1000, 5000, 2000, 8000, 2500, 3999))
        self.count('E', ['A'])
        self.count('W', ['B', 'C'])
        return self.start()

    def standard(self):
        self.open('E', 'east', [Cargo('A', 2400, 5000)], 'DE')
        self.open('W', 'west', [Cargo('B', 600, 5000), Cargo('C', 1200, 2000)], 'DW')
        self.count('E', ['A'])
        self.count('W', ['B', 'C'])
        return self.start()

    def move(self, item, movement, visit='W', unit='F1', operator='O1', minute=4,
             zone='general'):
        return self.do('start_unload', visit_id=visit, item_id=item,
                       movement_id=movement, destination=zone, unit_id=unit,
                       operator_id=operator, at=at(minute))

    def land(self, movement, minute=5):
        return self.do('finish_unload', movement_id=movement,
                       evidence='pallet placed and forks clear', at=at(minute))

    # -- pre-lift promises -------------------------------------------------

    def test_receiving_rear_limit_blocks_landing_before_any_lift(self):
        with self.assertRaises(Rejected) as caught:
            self.scenario()
        self.assertIn('rear_support_overload', caught.exception.issues)
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.transfers(), [])
        self.assertEqual(self.terminal.visit_status('E')['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(self.terminal.visit_status('W')['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(self.terminal.visit_status('E')['visit']['last_action'], at(1))

    def test_promised_landing_is_visible_but_vehicle_mass_is_physical(self):
        self.standard()
        west = self.terminal.visit_status('W')
        destination = west['destinations']['A']
        self.assertEqual(destination['landing_position_mm'], 10000)
        self.assertEqual(destination['receiving_vehicle'], 'TRUCK-W')
        self.assertEqual(destination['receiving_visit'], 'W')
        self.assertEqual([row['cargo']['id'] for row in west['cargo']], ['B', 'C'])
        self.assertEqual(west['vehicle']['mass_kg'], 2800)
        # A's mass and coordinate are the preview, not a booked actual load.
        self.assertEqual(self.terminal.landing_status('T1')['vehicle']['front_kg'], '1200')
        self.assertEqual(self.terminal.landing_status('T1')['vehicle']['rear_kg'], '4000')
        # The source deck's reactions exclude the lifted pallet already.
        self.assertEqual(self.terminal.visit_status('E')['vehicle']['mass_kg'], 1000)
        self.assertEqual(self.terminal.transfer_status('T1')['cargo']['state'], 'in_transfer')

    def test_source_and_receiving_checks_use_the_existing_business_rules(self):
        self.open('E', 'east', [Cargo('A', 2400, 5000)], 'DE')
        self.open('W', 'west', [Cargo('B', 600, 5000), Cargo('C', 1200, 2000)], 'DW')
        self.count('E', ['A'])
        # Receiving has not finished counting; the promised landing cannot be
        # accepted yet even though the lift itself looks safe.
        with self.assertRaises(Rejected) as caught:
            self.start()
        self.assertIn('count_entire_manifest_before_lifting', caught.exception.issues)
        self.count('W', ['B', 'C'])
        self.start()

    def test_landing_beyond_deck_or_above_reserved_mass_is_refused(self):
        self.open('E', 'east', [Cargo('A', 2400, 5000)], 'DE')
        self.open('W', 'west', [Cargo('B', 600, 5000), Cargo('C', 1200, 2000)], 'DW')
        self.count('E', ['A'])
        self.count('W', ['B', 'C'])
        with self.assertRaises(Rejected) as caught:
            self.start(position_mm=10001)
        self.assertIn('transfer_landing_outside_receiving_deck', caught.exception.issues)
        with self.assertRaises(Rejected) as caught:
            self.start(position_mm=3000)
        self.assertIn('front_support_overload', caught.exception.issues)

    def test_receiving_driver_must_confirm_and_be_distinct_from_witness(self):
        self.standard()
        before = self.terminal.visit_status('W')
        with self.assertRaises(Rejected):
            self.do('finish_transfer', movement_id='T1', driver_id='DE',
                    witness_id='marshal', evidence='landed', at=at(6))
        self.assertEqual(before, self.terminal.visit_status('W'))
        with self.assertRaises(Rejected):
            self.do('finish_transfer', movement_id='T1', driver_id='DW',
                    witness_id='DW', evidence='landed', at=at(6))
        self.assertEqual(self.terminal.visit_status('W')['cargo'][0]['state'], 'on_vehicle')

    # -- protection choice: per-request, not a frozen deck -----------------

    def test_unrelated_unloads_on_the_receiving_deck_stay_available(self):
        self.standard()
        # Toppling C alone is an ordinary unload and the landing still holds
        # (A on B alone is 0/4000).  The promise does not freeze the deck.
        self.move('C', 'MC', unit='F2', operator='O2')
        self.land('MC', 5)
        result = self.terminal.landing_status('T1')['vehicle']
        self.assertEqual((result['front_kg'], result['rear_kg']), ('0', '4000'))
        # Now removing B would strand A's landing, so that unload is refused.
        with self.assertRaises(Rejected) as caught:
            self.move('B', 'MB', unit='F2', operator='O2', minute=6)
        self.assertIn('support_lift_off', caught.exception.issues)

    def test_removing_C_then_B_would_lose_the_landing(self):
        self.standard()
        # -300 kg front reaction appears only after both B and C are gone.
        self.move('C', 'MC', unit='F2', operator='O2')
        self.land('MC', 5)
        with self.assertRaises(Rejected) as caught:
            self.move('B', 'MB', unit='F2', operator='O2', minute=6)
        self.assertIn('support_lift_off', caught.exception.issues)
        self.assertEqual(self.terminal.zone_status('general')['physical'], ['C'])
        # A can still land with B aboard at 0/4000, so the promise survives.
        self.do('finish_transfer', movement_id='T1', driver_id='DW',
                witness_id='marshal', evidence='landed', at=at(7))
        # C is landed, B and A remain: 1000 + 2400 + 600.
        self.assertEqual(self.terminal.visit_status('W')['vehicle']['mass_kg'], 4000)

    def test_landed_B_would_invalidate_the_promise_if_C_were_also_moved(self):
        self.standard()
        self.move('B', 'MB', unit='F2', operator='O2')
        self.land('MB')
        # B is gone.  C alone is still a safe physical unload, and the landing
        # still holds at 900/3700.  The next unload is the one that matters.
        self.assertTrue(self.terminal.landing_status('T1')['landing_feasible'])
        self.assertEqual(self.terminal.landing_status('T1')['vehicle']['front_kg'], '900')
        with self.assertRaises(Rejected) as caught:
            self.move('C', 'MC', unit='F2', operator='O2', minute=6)
        self.assertIn('support_lift_off', caught.exception.issues)
        self.assertEqual(self.terminal.zone_status('general')['incoming'], [])
        self.assertIn('T1', self.terminal.handling_status())
        # Dropping C alone was safe, but not with B already gone and with A
        # promised at 10000.  No stale allow-list survived from the promise.
        # A can still land at its confirmed point with B gone and C aboard.
        self.do('finish_transfer', movement_id='T1', driver_id='DW',
                witness_id='marshal', evidence='landed', at=at(6))
        self.assertEqual(self.terminal.visit_status('W')['vehicle']['front_kg'], '900')
        self.assertEqual(self.terminal.visit_status('W')['vehicle']['rear_kg'], '3700')

    def test_not_yet_landed_unload_keeps_resources_and_landing_intact(self):
        self.standard()
        self.move('B', 'MB', unit='F2', operator='O2')
        with self.assertRaises(Rejected) as caught:
            self.do('finish_transfer', movement_id='T1', driver_id='DW',
                    witness_id='marshal', evidence='landed', at=at(5))
        self.assertIn('another_lift_is_unresolved_on_this_vehicle', caught.exception.issues)
        # Settle that lift first; then the confirmed landing can be booked.
        self.land('MB')
        self.do('finish_transfer', movement_id='T1', driver_id='DW',
                witness_id='marshal', evidence='landed', at=at(6))
        self.assertEqual(self.terminal.visit_status('W')['cargo'][-1]['cargo']['id'], 'A')

    # -- landing and onward work ------------------------------------------

    def test_landing_books_the_pallet_and_releases_the_handling_pair(self):
        self.standard()
        receipt = self.do('finish_transfer', movement_id='T1', driver_id='DW',
                          witness_id='marshal', evidence='landed and forks clear', at=at(6))
        self.assertEqual(receipt['state'], 'landed')
        west = self.terminal.visit_status('W')
        self.assertEqual([row['cargo']['id'] for row in west['cargo']], ['B', 'C', 'A'])
        self.assertEqual(west['cargo'][2]['state'], 'on_vehicle')
        self.assertEqual(west['cargo'][2]['visit_id'], 'W')
        self.assertEqual(west['cargo'][2]['effective_position_mm'], 10000)
        self.assertEqual(west['vehicle']['mass_kg'], 5200)
        self.assertEqual((west['vehicle']['front_kg'], west['vehicle']['rear_kg']),
                         ('1200', '4000'))
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.visit_status('E')['destinations'], {})
        self.assertEqual(self.terminal.transfer_status('T1')['state'], 'landed')

    def test_source_departure_names_the_receiving_visit_and_blocks_until_landed(self):
        self.standard()
        self.do('sign_handover', visit_id='E', driver_id='DE',
                receiver_id='receiver', at=at(5))
        self.do('clear_bay', visit_id='E', witness='marshal',
                evidence='forks out and restraint released', at=at(6))
        with self.assertRaises(Rejected) as caught:
            self.do('depart', visit_id='E', at=at(7))
        self.assertIn('transfer_is_still_open_on_this_vehicle', caught.exception.issues)
        self.do('finish_transfer', movement_id='T1', driver_id='DW',
                witness_id='marshal', evidence='landed', at=at(8))
        departure = self.do('depart', visit_id='E', at=at(9))
        handed = departure['receipt']['cargo']['A']
        self.assertEqual(handed['receiving_visit'], 'W')
        self.assertEqual(handed['receiving_vehicle'], 'TRUCK-W')
        self.assertEqual(handed['landing_position_mm'], 10000)
        self.assertEqual(self.terminal.get(
            self.terminal.visit_status('E')['visit']['reservation_id']).status,
            Status.COMPLETED)
        self.assertEqual(self.terminal.transfer_status('T1')['state'], 'landed')
        # Only the receiving vehicle can now unload A, at its landed point.
        with self.assertRaises(ValueError):
            self.move('A', 'MA', visit='E', unit='F2', operator='O2', minute=10)
        self.move('A', 'MA', visit='W', unit='F2', operator='O2', minute=10)
        self.land('MA', 11)
        self.assertEqual(self.terminal.zone_status('general')['physical'], ['A'])
        self.assertEqual(self.terminal.visit_status('E')['visit']['handovers'][0]
                         ['cargo']['A'], handed)

    def test_receiving_departure_blocked_while_transfer_is_open(self):
        self.standard()
        before = self.terminal.visit_status('W')
        with self.assertRaises(Rejected):
            self.do('sign_handover', visit_id='W', driver_id='DW',
                    receiver_id='receiver', at=at(5))
        self.assertEqual(before, self.terminal.visit_status('W'))

    # -- witnessed return -------------------------------------------------

    def test_witnessed_return_restores_source_and_clears_promise(self):
        self.standard()
        with self.assertRaises(Rejected):
            self.do('return_transfer', movement_id='T1', witness_id='DE',
                    evidence='placed back', at=at(4))
        state = self.terminal.visit_status('E')
        self.assertEqual(state['cargo'][0]['state'], 'in_transfer')
        self.do('return_transfer', movement_id='T1', witness_id='marshal',
                evidence='cargo placed back in its marked position', at=at(5))
        east = self.terminal.visit_status('E')
        self.assertEqual(east['cargo'][0]['state'], 'on_vehicle')
        self.assertEqual(east['cargo'][0]['effective_position_mm'], 5000)
        self.assertEqual(east['vehicle']['mass_kg'], 3400)
        self.assertEqual(east['destinations'], {})
        west = self.terminal.visit_status('W')
        self.assertEqual([row['cargo']['id'] for row in west['cargo']], ['B', 'C'])
        self.assertEqual(self.terminal.handling_status(), {})
        self.assertEqual(self.terminal.transfer_status('T1')['state'], 'returned')

    def test_return_unblocks_an_unload_it_had_prevented(self):
        self.standard()
        self.move('B', 'MB', unit='F2', operator='O2')
        self.land('MB')
        with self.assertRaises(Rejected):
            self.move('C', 'MC', unit='F2', operator='O2')
        self.assertEqual(self.terminal.zone_status('general')['physical'], ['B'])
        self.do('return_transfer', movement_id='T1', witness_id='marshal',
                evidence='placed back', at=at(6))
        # With A no longer promised, C's own physical unload is safe again.
        self.move('C', 'MC', unit='F2', operator='O2', minute=7)
        self.land('MC', 8)
        self.assertEqual(self.terminal.zone_status('general')['physical'], ['B', 'C'])
        self.assertEqual(self.terminal.visit_status('W')['destinations'], {})

    # -- replay -----------------------------------------------------------

    def test_replayed_landing_and_return_do_not_move_freight_again(self):
        self.standard()
        arguments = dict(movement_id='T1', driver_id='DW', witness_id='marshal',
                         evidence='landed', at=at(6))
        landed = self.terminal.perform('finish_transfer', 'land-once', **arguments)
        before = self.terminal.visit_status('W')
        replayed = self.terminal.perform('finish_transfer', 'land-once', **arguments)
        self.assertEqual(landed, replayed)
        self.assertEqual(before, self.terminal.visit_status('W'))
        # A second, differently identified landing request is refused, not
        # executed twice.
        with self.assertRaises(Rejected):
            self.do('finish_transfer', **arguments)

    def test_replayed_return_keeps_original_answer(self):
        self.standard()
        arguments = dict(movement_id='T1', witness_id='marshal',
                         evidence='placed back', at=at(5))
        returned = self.terminal.perform('return_transfer', 'return-once', **arguments)
        state = self.terminal.visit_status('E')
        again = self.terminal.perform('return_transfer', 'return-once', **arguments)
        self.assertEqual(returned, again)
        self.assertEqual(state, self.terminal.visit_status('E'))
        with self.assertRaises(Rejected):
            self.do('return_transfer', **arguments)


if __name__ == '__main__':
    unittest.main()
