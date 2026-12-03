"""Acceptance tests for emergency relocation orders.

The fixture reproduces the fault-zone layout from the task:

* closed ``S`` holds only ``A`` (oxidizer, 500 kg, one pallet space);
* open ``X`` holds ``C`` (flammable) and is licensed for both hazard classes,
  two pallets / 1000 kg;
* open ``Y`` holds ``D`` (oxidizer), licensed for both classes, one pallet /
  500 kg;
* empty ``T`` and ``U`` accept oxidizers only, one pallet / 500 kg each;
* ``A`` may finish in ``X`` and rest in ``T`` or ``U``;
* ``D`` may finish in ``X`` and rest only in ``T``;
* ``C`` may only be moved to its final zone ``Y``.

Every pallet is first landed through the public visit/unload/handover/departure
entry, so the original signed receipt survives untouched and the emergency work
is genuinely registered for freight a departed vehicle left behind.
"""

from datetime import datetime, timedelta, timezone
import unittest

from dock_readiness import (Cargo, Dock, Envelope, Inspection, MobileUnit, Operator,
                            Rejected, Terminal, VehicleProfile, Window, Zone)


BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(minutes):
    return BASE + timedelta(minutes=minutes)


LOAD = Envelope(10, 3, 4, 10000)
PROFILE = VehicleProfile(10000, 1000, 5000, 2000, 8000, 6000, 6000)

PUZZLE_ZONES = [
    Zone('S', 500, 1, {'oxidizer'}),
    Zone('X', 1000, 2, {'general', 'flammable', 'oxidizer'}),
    Zone('Y', 500, 1, {'general', 'flammable', 'oxidizer'}),
    Zone('T', 500, 1, {'oxidizer'}),
    Zone('U', 500, 1, {'oxidizer'}),
    Zone('R', 5000, 5, {'general', 'flammable', 'oxidizer'}),
    Zone('SRC', 5000, 5, {'general', 'flammable', 'oxidizer'}),
]
ZONE_IDS = ['S', 'X', 'Y', 'T', 'U', 'R', 'SRC']

ROUTES = {
    'A': {'final_zone': 'X', 'temporary_zones': ['T', 'U']},
    'D': {'final_zone': 'X', 'temporary_zones': ['T']},
    'C': {'final_zone': 'Y', 'temporary_zones': []},
}

FOUR_STEP = [('D', 'Y', 'T'), ('C', 'X', 'Y'), ('A', 'S', 'X'), ('D', 'T', 'X')]
CLEAR_SOURCE_FIVE = [('A', 'S', 'U'), ('D', 'Y', 'T'), ('C', 'X', 'Y'),
                     ('A', 'U', 'X'), ('D', 'T', 'X')]
AFTER_A_U_REMAINING = [('D', 'Y', 'T'), ('C', 'X', 'Y'), ('A', 'U', 'X'),
                       ('D', 'T', 'X')]


def triples(plan):
    return [(step['item_id'], step['from_zone'], step['to_zone'])
            for step in plan['steps']]


class EmergencyRelocationTests(unittest.TestCase):
    def setUp(self):
        self.seq = 0
        self.clock = 200
        self.dock_seq = 0
        docks = [Dock(f'd{i}', LOAD, {'restraint', 'lift'}) for i in range(8)]
        self.terminal = Terminal(
            docks, PUZZLE_ZONES,
            [MobileUnit('F1', 3000, 'lift'), MobileUnit('F2', 3000, 'lift')],
            [Operator('O1', {'lift'}, Window(at(0), at(10000))),
             Operator('O2', {'lift'}, Window(at(0), at(10000)))])
        for dock in docks:
            for equipment in ('restraint', 'lift'):
                self.terminal.record_inspection(
                    Inspection(dock.id, equipment, Window(at(0), at(10000)), True))
        for unit in ('F1', 'F2'):
            self.terminal.perform('inspect_mobile', f'check-{unit}', unit_id=unit,
                                  at=at(0), expires=at(10000), passed=True,
                                  evidence='daily physical check')

    def tick(self):
        self.clock += 1
        return at(self.clock)

    def do(self, action, rid=None, **arguments):
        self.seq += 1
        return self.terminal.perform(action, rid or f'r{self.seq}', **arguments)

    def next_dock(self):
        dock = f'd{self.dock_seq}'
        self.dock_seq += 1
        return dock

    def land_departed(self, visit, vehicle, driver, cargo, zone, accepted=True):
        """Run the full public visit flow and leave a landed, signed pallet."""
        dock = self.next_dock()
        booking = self.terminal.reserve(dock, LOAD, Window(at(0), at(10000)))
        self.terminal.arrive(booking.id, self.tick())
        self.do('open_visit', f'open-{visit}', reservation_id=booking.id,
                visit_id=visit, vehicle_id=vehicle, driver_id=driver,
                expected_seal='SEAL', observed_seal='SEAL', profile=PROFILE,
                cargo=[cargo], at=self.tick())
        self.do('scan', f'scan-{visit}', visit_id=visit, item_id=cargo.id,
                evidence='number physically checked', at=self.tick())
        self.do('start_unload', f'start-{cargo.id}', visit_id=visit,
                item_id=cargo.id, movement_id=f'M-{cargo.id}', destination=zone,
                unit_id='F1', operator_id='O1', at=self.tick())
        self.do('finish_unload', f'land-{cargo.id}', movement_id=f'M-{cargo.id}',
                evidence='pallet landed and forks clear', at=self.tick())
        self.do('inspect_cargo', f'inspect-{cargo.id}', visit_id=visit,
                item_id=cargo.id, passed=accepted,
                observation='receiving inspection passed' if accepted else 'packaging damaged',
                at=self.tick())
        if not accepted:
            self.do('acknowledge', f'ack-q-{cargo.id}', visit_id=visit,
                    difference=f'quality:{cargo.id}', driver_id=driver,
                    receiver_id='receiver-witness', explanation='jointly recorded damage',
                    at=self.tick())
        self.do('sign_handover', f'sign-{visit}', visit_id=visit, driver_id=driver,
                receiver_id='receiver-witness', at=self.tick())
        self.do('clear_bay', f'clear-{visit}', visit_id=visit, witness='yard-marshal',
                evidence='bay clear and restraint released', at=self.tick())
        self.do('depart', f'depart-{visit}', visit_id=visit, at=self.tick())

    def start_claim(self, visit, vehicle, driver, cargo, zone, movement):
        """Open an active visit and leave an in-transit destination claim."""
        dock = self.next_dock()
        booking = self.terminal.reserve(dock, LOAD, Window(at(0), at(10000)))
        self.terminal.arrive(booking.id, self.tick())
        self.do('open_visit', f'open-{visit}', reservation_id=booking.id,
                visit_id=visit, vehicle_id=vehicle, driver_id=driver,
                expected_seal='SEAL', observed_seal='SEAL', profile=PROFILE,
                cargo=[cargo], at=self.tick())
        self.do('scan', f'scan-{visit}', visit_id=visit, item_id=cargo.id,
                evidence='number physically checked', at=self.tick())
        self.do('start_unload', f'start-{movement}', visit_id=visit,
                item_id=cargo.id, movement_id=movement, destination=zone,
                unit_id='F1', operator_id='O1', at=self.tick())

    def build_puzzle(self, u_open=True, quarantine=False):
        self.land_departed('VA', 'TRUCK-A', 'DRIVER-A',
                           Cargo('A', 500, 4000, 'oxidizer'), 'S', accepted=True)
        self.land_departed('VC', 'TRUCK-C', 'DRIVER-C',
                           Cargo('C', 500, 4000, 'flammable'), 'X', accepted=True)
        self.land_departed('VD', 'TRUCK-D', 'DRIVER-D',
                           Cargo('D', 500, 4000, 'oxidizer'), 'Y', accepted=True)
        if quarantine:
            self.land_departed('VQ', 'TRUCK-Q', 'DRIVER-Q',
                               Cargo('Q', 500, 4000, 'general'), 'R', accepted=False)
        self.do('close_zone', 'close-S', zone_id='S', reason='receiving sprinkler broken')
        if not u_open:
            self.do('close_zone', 'close-U', zone_id='U', reason='U closed for maintenance')

    def open_order(self, order_id='O1', routes=None, rid=None):
        return self.do('open_relocation_order', rid or f'open-{order_id}',
                       order_id=order_id, source_zone='S', routes=routes or ROUTES,
                       evidence='keeper opens emergency relocation with site credential',
                       keeper_id='keeper-zhang', at=self.tick())

    def confirm(self, request_id, order_id, item, destination, evidence='witnessed move',
                minute=None):
        return self.terminal.perform(
            'confirm_relocation_move', request_id, order_id=order_id, item_id=item,
            destination=destination, evidence=evidence,
            at=at(minute) if minute is not None else self.tick())

    def zone_map(self):
        return {zone_id: self.terminal.zone_status(zone_id) for zone_id in ZONE_IDS}

    # -- planning and the U-closed deadlock branch -----------------------

    def test_plan_finds_executable_sequence_and_query_moves_nothing(self):
        self.build_puzzle(u_open=False)
        self.open_order()
        before = self.zone_map()
        plan = self.terminal.relocation_plan('O1')
        self.assertTrue(plan['feasible'])
        self.assertEqual(triples(plan), FOUR_STEP)
        self.assertEqual(plan['step_count'], 4)
        self.assertEqual(triples(plan['shortest']), FOUR_STEP)
        self.assertFalse(plan['source_clear'])
        # The query is a detached read: every zone snapshot is unchanged.
        self.assertEqual(self.zone_map(), before)
        self.assertEqual(self.terminal.relocation_status('O1')['move_count'], 0)
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])

    def test_default_plan_steps_can_be_confirmed_one_by_one_to_completion(self):
        self.build_puzzle(u_open=True)
        self.open_order('O1')
        plan = self.terminal.relocation_plan('O1')
        self.assertEqual(triples(plan), CLEAR_SOURCE_FIVE)
        # Confirm exactly the sequence the query returned, one pallet at a
        # time; every step is accepted because the suffix stays completable.
        for index, step in enumerate(plan['steps'], 1):
            result = self.confirm(f'plan-step-{index}', 'O1', step['item_id'],
                                  step['to_zone'],
                                  evidence=f'confirmed {step["item_id"]} to {step["to_zone"]}',
                                  minute=700 + index)
            self.assertEqual(result['move_count'], index)
        self.do('complete_relocation_order', 'complete-plan', order_id='O1',
                evidence='default sequence finished with witness', at=at(720))
        self.assertEqual(self.terminal.zone_status('X')['physical'], ['A', 'D'])
        self.assertEqual(self.terminal.zone_status('Y')['physical'], ['C'])
        self.assertEqual(sorted(row['cargo']['id']
                                for row in self.terminal.available_cargo()),
                         ['A', 'C', 'D'])

    def test_locally_legal_a_to_t_that_deadlocks_d_is_rejected(self):
        self.build_puzzle(u_open=False)
        self.open_order()
        with self.assertRaises(Rejected) as caught:
            self.confirm('bad-A-T', 'O1', 'A', 'T',
                         evidence='keeper tries the direct T landing', minute=300)
        self.assertEqual(caught.exception.issues[0], 'emergency_move_blocks_completion')
        # No new position and no move credential survived the failed submit.
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])
        self.assertEqual(self.terminal.zone_status('T')['physical'], [])
        self.assertEqual(self.terminal.zone_status('T')['incoming'], [])
        status = self.terminal.relocation_status('O1')
        self.assertEqual(status['move_count'], 0)
        self.assertEqual(status['state'], 'open')
        # The failed request id was not cached: the same corrected-or-replayed
        # request is evaluated again rather than returning a stored answer.
        with self.assertRaises(Rejected):
            self.confirm('bad-A-T', 'O1', 'A', 'T', minute=301)
        # The feasible order remains queryable with A still in S.
        plan = self.terminal.relocation_plan('O1')
        self.assertTrue(plan['feasible'])
        self.assertEqual(triples(plan)[0], ('D', 'Y', 'T'))
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])

    def test_t_claim_blocks_plan_and_original_redirect_restores_it(self):
        self.build_puzzle(u_open=False)
        self.open_order()
        # Another active vehicle has a qualified oxidizer claim on T's sole
        # slot; T's physical list is still empty.
        self.start_claim('VP', 'TRUCK-P', 'DRIVER-P',
                         Cargo('P', 500, 4000, 'oxidizer'), 'T', 'M-P')
        t_status = self.terminal.zone_status('T')
        self.assertEqual(t_status['physical'], [])
        self.assertEqual(t_status['incoming'], ['P'])
        self.assertEqual(t_status['spaces_committed'], 1)
        self.assertEqual(t_status['mass_committed_kg'], 500)

        blocked = self.terminal.relocation_plan('O1')
        self.assertFalse(blocked['feasible'])
        self.assertEqual(blocked['blocked_reason'], 'no_legal_next_move')
        self.assertEqual(blocked['steps'], [])
        # Submitting D into T is re-checked against the claim and refused.
        with self.assertRaises(Rejected) as caught:
            self.confirm('bad-D-T', 'O1', 'D', 'T', minute=400)
        self.assertEqual(caught.exception.issues[0], 'emergency_move_rule_violation')
        self.assertIn('capacity exceeded', caught.exception.issues[1])
        self.assertEqual(self.terminal.zone_status('T')['incoming'], ['P'])
        self.assertEqual(self.terminal.relocation_status('O1')['move_count'], 0)

        # Use the original change-destination operation to move the claim out.
        self.do('pause_unload', 'pause-MP', movement_id='M-P',
                reason='T must be freed for the emergency order', at=self.tick())
        self.do('redirect_unload', 'redirect-MP', movement_id='M-P', destination='R',
                evidence='claim redirected to spare staging zone R', at=self.tick())
        self.assertEqual(self.terminal.zone_status('T')['incoming'], [])
        self.assertEqual(self.terminal.zone_status('R')['incoming'], ['P'])

        plan = self.terminal.relocation_plan('O1')
        self.assertTrue(plan['feasible'])
        self.assertEqual(triples(plan), FOUR_STEP)

    # -- the U-open strategy choice and the full stop/resume/close cycle ----

    def test_default_clear_source_path_stop_resume_close_and_availability(self):
        self.build_puzzle(u_open=True, quarantine=True)
        receipts = {
            visit: self.terminal.visit_status(visit)['visit']['handovers'][-1]
            for visit in ('VA', 'VC', 'VD', 'VQ')
        }
        self.assertEqual(receipts['VA']['cargo']['A'],
                         dict(state='accepted', location='zone:S'))

        self.open_order()
        plan = self.terminal.relocation_plan('O1')
        # The implementation defaults to handing the fault zone to repair as
        # early as possible: the recommended first move is A S -> U.
        self.assertEqual(plan['policy'], 'clear_source')
        self.assertEqual(triples(plan)[0], ('A', 'S', 'U'))
        self.assertEqual(triples(plan), CLEAR_SOURCE_FIVE)
        self.assertEqual(plan['source_clear_step'], 1)
        # The same order/rules also expose the fewer-moves arrangement.
        self.assertEqual(triples(plan['shortest']), FOUR_STEP)
        self.assertEqual(plan['shortest']['source_clear_step'], 3)

        # First physical confirmation of the default sequence.
        first = self.terminal.perform(
            'confirm_relocation_move', 'confirm-A-U', order_id='O1', item_id='A',
            destination='U', evidence='A carried to U; keeper and witness sign',
            at=at(500))
        self.assertEqual(first['move_count'], 1)
        self.assertEqual(first['moves'][0]['item_id'], 'A')
        self.assertEqual(first['moves'][0]['from_zone'], 'S')
        self.assertEqual(first['moves'][0]['to_zone'], 'U')
        self.assertEqual(first['moves'][0]['kind'], 'temporary')
        self.assertEqual(first['moves'][0]['evidence'],
                         'A carried to U; keeper and witness sign')

        # Public result of the chosen first move: S is physically and
        # claim-wise empty and can go to maintenance, although the order lives.
        after_first = self.terminal.relocation_plan('O1')
        self.assertTrue(after_first['source_clear'])
        self.assertEqual(triples(after_first), AFTER_A_U_REMAINING)
        self.assertEqual(self.terminal.zone_status('S')['physical'], [])
        self.assertEqual(self.terminal.zone_status('S')['incoming'], [])
        self.assertEqual(self.terminal.zone_status('U')['physical'], ['A'])
        self.assertEqual(self.terminal.relocation_status('O1')['state'], 'open')

        # Order pallets are hidden from the picking clerk even though A now
        # sits accepted in the open zone U (and C/D are in open X/Y).
        self.assertEqual([row['cargo']['id'] for row in self.terminal.available_cargo()], [])
        self.assertEqual(self.terminal.available_cargo('U'), [])
        self.assertEqual([row['cargo']['id'] for row in self.terminal.available_cargo('X')], [])
        self.assertEqual([row['cargo']['id'] for row in self.terminal.available_cargo('Y')], [])

        # Replaying the completed request returns the original answer and does
        # not move A a second time or duplicate the witness record.
        replayed = self.terminal.perform(
            'confirm_relocation_move', 'confirm-A-U', order_id='O1', item_id='A',
            destination='U', evidence='A carried to U; keeper and witness sign',
            at=at(500))
        self.assertEqual(replayed, first)
        self.assertEqual(self.terminal.relocation_status('O1')['move_count'], 1)
        self.assertEqual(self.terminal.zone_status('U')['physical'], ['A'])

        # Ordinary freight work can still use genuinely free capacity; here an
        # active vehicle claims spare room in R without touching the order.
        self.start_claim('VE', 'TRUCK-E', 'DRIVER-E',
                         Cargo('E', 500, 4000, 'general'), 'R', 'M-E')
        self.assertEqual(self.terminal.zone_status('R')['incoming'], ['E'])
        self.assertTrue(self.terminal.relocation_plan('O1')['feasible'])

        # --- 停办: the actual closure of Y after the first move -------------
        self.do('close_zone', 'close-Y', zone_id='Y',
                reason='Y physically isolated while the move is under way')
        blocked_y = self.terminal.relocation_plan('O1')
        self.assertFalse(blocked_y['feasible'])
        self.assertEqual(blocked_y['blocked_reason'], 'no_completion_sequence')
        with self.assertRaises(Rejected) as caught:
            self.confirm('bad-C-Y', 'O1', 'C', 'Y', minute=520)
        self.assertEqual(caught.exception.issues[0], 'emergency_move_rule_violation')
        self.assertIn('storage zone is closed', caught.exception.issues[1])
        # The first pallet's new position and witness are retained.
        status = self.terminal.relocation_status('O1')
        self.assertEqual(status['move_count'], 1)
        self.assertEqual(status['moves'][0]['to_zone'], 'U')
        self.assertEqual(status['moves'][0]['evidence'],
                         'A carried to U; keeper and witness sign')
        self.assertEqual(self.terminal.zone_status('U')['physical'], ['A'])
        self.assertEqual(self.terminal.zone_status('Y')['physical'], ['D'])

        # The order itself can also be suspended and resumed from the entry.
        suspended = self.do('suspend_relocation_order', 'suspend-O1', order_id='O1',
                            reason='awaiting Y reopening', at=self.tick())
        self.assertEqual(suspended['state'], 'suspended')
        with self.assertRaises(Rejected) as caught:
            self.confirm('suspended-D-T', 'O1', 'D', 'T', minute=530)
        self.assertEqual(caught.exception.issues[0], 'emergency_order_suspended')
        self.assertEqual(self.terminal.relocation_status('O1')['move_count'], 1)
        resumed = self.do('resume_relocation_order', 'resume-O1', order_id='O1',
                          evidence='conditions reviewed; resume relocation', at=self.tick())
        self.assertEqual(resumed['state'], 'open')

        # --- 续办: Y reopens and work continues from the real positions -----
        self.do('reopen_zone', 'reopen-Y', zone_id='Y', evidence='Y inspected and reopened')
        continuing = self.terminal.relocation_plan('O1')
        self.assertTrue(continuing['feasible'])
        self.assertEqual(triples(continuing), AFTER_A_U_REMAINING)

        for request_id, item, destination, minute, evidence in (
                ('step-D-T', 'D', 'T', 600, 'D moved Y to T; witness W2'),
                ('step-C-Y', 'C', 'Y', 601, 'C moved X to Y; witness W3'),
                ('step-A-X', 'A', 'X', 602, 'A moved U to X; witness W4'),
                ('step-D-X', 'D', 'X', 603, 'D moved T to X; witness W5')):
            result = self.confirm(request_id, 'O1', item, destination,
                                 evidence=evidence, minute=minute)
            self.assertEqual(result['state'], 'open')

        x_status = self.terminal.zone_status('X')
        self.assertEqual(x_status['physical'], ['A', 'D'])
        self.assertEqual(x_status['mass_used_kg'], 1000)
        self.assertEqual(x_status['spaces_committed'], 2)
        self.assertEqual(self.terminal.zone_status('Y')['physical'], ['C'])
        self.assertEqual(self.terminal.zone_status('T')['physical'], [])
        self.assertEqual(self.terminal.zone_status('U')['physical'], [])
        self.assertEqual(self.terminal.zone_status('S')['physical'], [])

        # Cargo stays hidden until the order is closed with witness evidence.
        self.assertEqual([row['cargo']['id'] for row in self.terminal.available_cargo()], [])

        # --- 结单 -----------------------------------------------------------
        completed = self.terminal.perform(
            'complete_relocation_order', 'complete-O1', order_id='O1',
            evidence='all pallets at designated final zones; joint final witness',
            at=at(700))
        self.assertEqual(completed['state'], 'completed')
        self.assertEqual(completed['move_count'], 5)
        self.assertEqual([m['seq'] for m in completed['moves']], [1, 2, 3, 4, 5])
        replayed_complete = self.terminal.perform(
            'complete_relocation_order', 'complete-O1', order_id='O1',
            evidence='all pallets at designated final zones; joint final witness',
            at=at(700))
        self.assertEqual(replayed_complete, completed)

        # Accepted order pallets become allocatable again; the originally
        # quality-isolated Q stays quarantined and therefore unavailable.
        self.assertEqual(sorted(row['cargo']['id']
                                for row in self.terminal.available_cargo()),
                         ['A', 'C', 'D'])
        self.assertEqual([row['cargo']['id']
                          for row in self.terminal.available_cargo('X')], ['A', 'D'])
        self.assertEqual([row['cargo']['id']
                          for row in self.terminal.available_cargo('Y')], ['C'])
        self.assertEqual(self.terminal._cargo.freight['Q'].state, 'quarantined')
        self.assertNotIn('Q', [row['cargo']['id']
                               for row in self.terminal.available_cargo()])

        # zone_status shows the current落点; visit_status shows the original
        # signed receipt, which still records signing-time position/state.
        for visit, receipt in receipts.items():
            current = self.terminal.visit_status(visit)['visit']['handovers'][-1]
            self.assertEqual(current, receipt)
        self.assertEqual(receipts['VA']['cargo']['A'],
                         dict(state='accepted', location='zone:S'))
        self.assertEqual(self.terminal.visit_status('VA')['cargo'][0]['location'], 'zone:X')
        self.assertEqual(receipts['VD']['cargo']['D'],
                         dict(state='accepted', location='zone:Y'))
        self.assertEqual(self.terminal.visit_status('VD')['cargo'][0]['location'], 'zone:X')
        self.assertEqual(receipts['VC']['cargo']['C'],
                         dict(state='accepted', location='zone:X'))
        self.assertEqual(self.terminal.visit_status('VC')['cargo'][0]['location'], 'zone:Y')
        self.assertEqual(receipts['VQ']['cargo']['Q'],
                         dict(state='quarantined', location='zone:R'))

        # The source stayed closed for the whole order; once closed out the
        # maintenance handover can reopen it through the normal entry.
        self.assertIsNotNone(self.terminal.zone_status('S')['closed'])
        self.do('reopen_zone', 'reopen-S', zone_id='S',
                evidence='maintenance crew takes the repaired empty zone')
        self.assertIsNone(self.terminal.zone_status('S')['closed'])

    def test_min_moves_arrangement_driven_explicitly_first_confirm_leaves_s_occupied(self):
        self.build_puzzle(u_open=True)
        self.open_order('O2')
        plan = self.terminal.relocation_plan('O2', policy='min_moves')
        self.assertEqual(triples(plan), FOUR_STEP)
        self.assertEqual(triples(plan)[0], ('D', 'Y', 'T'))

        # The duty officer chooses the fewer-moves arrangement and confirms the
        # planner's first step directly.
        self.confirm('mm-1', 'O2', 'D', 'T', evidence='D to T', minute=610)
        status = self.terminal.relocation_status('O2')
        self.assertEqual([(m['item_id'], m['from_zone'], m['to_zone'])
                         for m in status['moves']], [('D', 'Y', 'T')])
        # Unlike the clear-source default, S still holds A after this first
        # confirmation and cannot yet be handed to maintenance.
        self.assertEqual(self.terminal.zone_status('S')['physical'], ['A'])
        self.assertFalse(self.terminal.relocation_plan('O2')['source_clear'])

        for request_id, item, destination, minute in (
                ('mm-2', 'C', 'Y', 611), ('mm-3', 'A', 'X', 612),
                ('mm-4', 'D', 'X', 613)):
            self.confirm(request_id, 'O2', item, destination,
                         evidence=f'{item} to {destination}', minute=minute)
        self.do('complete_relocation_order', 'complete-O2', order_id='O2',
                evidence='all final', at=self.tick())
        self.assertEqual(self.terminal.zone_status('X')['physical'], ['A', 'D'])
        self.assertEqual(self.terminal.zone_status('Y')['physical'], ['C'])
        self.assertEqual(sorted(row['cargo']['id']
                              for row in self.terminal.available_cargo()),
                         ['A', 'C', 'D'])

    # -- public entry alias spellings and loose route shapes ---------------

    def test_alias_actions_and_loose_route_arguments_run_full_order(self):
        self.build_puzzle(u_open=True)
        routes = [
            {'pallet_id': 'A', 'final_zone': 'X', 'temporary_zones': ['T', 'U']},
            {'pallet_id': 'D', 'final_zone': 'X', 'temporary_zones': ['T']},
            {'pallet_id': 'C', 'final_zone': 'Y', 'temporary_zones': []},
        ]
        opened = self.terminal.perform(
            'open_emergency_move', 'alias-open', move_id='O9', source='S',
            pallets=routes, witness='alias opening evidence', when=at(10))
        self.assertEqual(opened['id'], 'O9')
        self.assertEqual(opened['routes']['A']['temporary_zones'], ['T', 'U'])

        # Direct query alias with the same semantics.
        plan = self.terminal.plan_emergency_move('O9')
        self.assertTrue(plan['feasible'])
        self.assertEqual(triples(plan['shortest']), FOUR_STEP)

        # Full fewer-moves walk through alias action/argument names.
        for request_id, number, target, minute in (
                ('alias-m1', 'D', 'T', 20), ('alias-m2', 'C', 'Y', 21),
                ('alias-m3', 'A', 'X', 22), ('alias-m4', 'D', 'X', 23)):
            self.terminal.perform(
                'confirm_emergency_move', request_id, relocation_id='O9',
                number=number, target=target, witness=f'witness for {number}',
                when=at(minute))
        done = self.terminal.perform(
            'complete_emergency_move', 'alias-done', relocation_id='O9',
            witness='alias closing evidence', when=at(30))
        self.assertEqual(done['state'], 'completed')
        self.assertEqual(self.terminal.emergency_status('O9')['state'], 'completed')
        # A plan query through perform also works and is read-only.
        queried = self.terminal.perform('plan_emergency_move', 'alias-plan',
                                         move_id='O9')
        self.assertTrue(queried['feasible'])
        self.assertEqual(queried['steps'], [])
        self.assertEqual(self.terminal.zone_status('X')['physical'], ['A', 'D'])

    # -- opening validation and pallet exclusivity ------------------------

    def test_open_requires_closed_source(self):
        self.build_puzzle()
        with self.assertRaises(Rejected) as caught:
            self.terminal.perform(
                'open_relocation_order', 'open-bad-source', order_id='OX',
                source_zone='X', routes=ROUTES, evidence='e', at=self.tick())
        self.assertEqual(caught.exception.issues[0],
                         'emergency_source_zone_must_be_closed')

    def test_open_requires_every_source_pallet_listed(self):
        self.build_puzzle()
        partial = {'D': ROUTES['D'], 'C': ROUTES['C']}
        with self.assertRaises(Rejected) as caught:
            self.open_order('O-MISSING', routes=partial, rid='open-missing')
        self.assertEqual(caught.exception.issues[0],
                         'emergency_source_pallets_not_listed')
        self.assertIn('A', caught.exception.issues)

    def test_same_pallet_cannot_join_two_open_orders(self):
        self.build_puzzle()
        self.open_order('O1')
        with self.assertRaises(Rejected) as caught:
            self.open_order('O2', rid='open-O2')
        self.assertEqual(caught.exception.issues[0],
                         'emergency_pallet_already_on_open_order')
        self.assertIn('A', caught.exception.issues)

    def test_open_rejects_unknown_cargo_and_unknown_zone(self):
        self.build_puzzle()
        bad_cargo = {'A': ROUTES['A'],
                     'GHOST': {'final_zone': 'X', 'temporary_zones': []}}
        with self.assertRaises(Rejected) as caught:
            self.open_order('O-GHOST', routes=bad_cargo, rid='open-ghost')
        self.assertEqual(caught.exception.issues[0], 'emergency_unknown_cargo')
        bad_zone = {'A': {'final_zone': 'NOWHERE', 'temporary_zones': []}}
        with self.assertRaises(Rejected) as caught:
            self.open_order('O-ZONE', routes=bad_zone, rid='open-zone')
        self.assertEqual(caught.exception.issues[0], 'emergency_unknown_zone')

    def test_open_rejected_when_source_still_has_incoming_claim(self):
        # A spacious source holds B1 physically and still has an unresolved
        # destination claim for X1 when the keeper tries to open the order.
        self.land_departed('VB', 'TRUCK-B', 'DRIVER-B',
                           Cargo('B1', 500, 4000, 'oxidizer'), 'SRC', accepted=True)
        self.start_claim('VX', 'TRUCK-X2', 'DRIVER-X2',
                         Cargo('X1', 500, 4000, 'oxidizer'), 'SRC', 'MX-SRC')
        self.do('close_zone', 'close-SRC', zone_id='SRC', reason='fault')
        self.assertEqual(self.terminal.zone_status('SRC')['incoming'], ['X1'])
        with self.assertRaises(Rejected) as caught:
            self.terminal.perform(
                'open_relocation_order', 'open-src-claim', order_id='O-SRC',
                source_zone='SRC',
                routes={'B1': {'final_zone': 'X', 'temporary_zones': []}},
                evidence='opening attempt', at=self.tick())
        self.assertEqual(caught.exception.issues[0],
                         'emergency_source_has_incoming_claims')
        self.assertIn('X1', caught.exception.issues)
        # No order was registered and the source keeps its physical pallet.
        with self.assertRaises(Rejected):
            self.terminal.relocation_status('O-SRC')
        self.assertEqual(self.terminal.zone_status('SRC')['physical'], ['B1'])


if __name__ == '__main__':
    unittest.main()
