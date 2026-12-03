"""Smoke test for the runnable early-departure drill transcript."""

import unittest

from dock_readiness.early_demo import early_demo


class EarlyDemoTests(unittest.TestCase):
    def test_transcript_walks_the_required_handover(self):
        report = early_demo()
        by_step = {step['step']: step for step in report['transcript']}

        self.assertFalse(by_step['V2 first arrival at window start (40m): refused, V1 still occupies']['ok'])
        self.assertEqual(
            by_step['V2 first arrival at window start (40m): refused, V1 still occupies']['issues'],
            ['dock_occupied'])

        release = by_step['V1 witnessed early departure at 45m']['result']
        self.assertTrue(release['pending_sign'])
        self.assertEqual(release['witness'], 'OFFICER-ZHOU')
        self.assertEqual(release['release']['cargo']['A'],
                         dict(state='accepted', location='zone:R'))

        self.assertEqual(
            by_step['V2 retry arrival stamped 44m (before actual release): refused']['issues'],
            ['arrival_before_last_completion'])
        self.assertTrue(by_step['V2 arrival at actual release time 45m: occupies']['ok'])

        blocked_b = by_step['V2 attempt B lift into full R before A moves: refused by floor capacity']
        self.assertFalse(blocked_b['ok'])
        self.assertIn('storage pallet capacity exceeded', blocked_b['message'])

        move = by_step['Witnessed A relocation R -> S chained to departure record']['result']
        self.assertEqual(move['relocation']['from_zone'], 'R')
        self.assertEqual(move['relocation']['to_zone'], 'S')
        self.assertEqual(move['relocation']['witness'], 'KEEPER-LIN')

        self.assertFalse(by_step['Direct V1 sign with unconfirmed seal: refused']['ok'])
        self.assertTrue(by_step['V1 sign handover after confirmation']['ok'])
        self.assertEqual(report['v1_receipt_cargo']['A'],
                         dict(state='accepted', location='zone:S'))
        # The departure evidence keeps the original R destination and the chain.
        self.assertEqual(report['v1_departure_evidence']['cargo']['A'],
                         dict(state='accepted', location='zone:R'))
        self.assertEqual(report['v1_departure_evidence']['relocations'][0]['to_zone'], 'S')

        self.assertEqual(report['available_while_v1_pending'], ['C'])
        self.assertEqual(sorted(report['available_after_v1_sign']), ['A', 'C'])
        self.assertTrue(report['replay_returns_original'])
        self.assertEqual(report['zones_final']['R']['physical'], ['B'])
        self.assertEqual(report['zones_final']['S']['physical'], ['A'])
        self.assertEqual(report['zones_final']['G']['physical'], ['C'])
        self.assertEqual(report['v2_departure']['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
