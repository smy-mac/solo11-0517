import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from pave import compaction, curing, joint, mix, query, service, store, strip
from pave.service import execute
from pave.demo import (SCENARIOS, Scenario, batch, defective, external, joint_rules,
                       open_seam, paving, plant, prepare, rejected, run, seal, seam,
                       unload)


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parent
        for module in (mix, strip, compaction, joint, curing, store, query, service):
            print(module.__file__)
            assert Path(module.__file__).resolve().is_relative_to(root / 'pave')

    def setUp(self):
        directory = TemporaryDirectory(prefix='pave-test-')
        self.addCleanup(directory.cleanup)
        self.s = Scenario(Path(directory.name) / 'ledger.sqlite')
        self.addCleanup(self.s.store.db.close)

    def test_offline_scenarios(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                result = run(scenario)
                self.assertTrue(result['report'])
                self.assertTrue(all(r['event_id'] for r in result['receipts']))

    def test_missing_components_and_fractional_tail(self):
        s = self.s
        plant(s, 1)
        recipe = s.store.get('recipe_version', 'R', ordered=False)
        recipe.update(sieves=[[1, [0, 10000]], [2, [0, 10000]]], binder_ratio=[0, 1],
                      temperature=[-10000, 2000], mass_range=[1, 100])
        s.send('mix.publish-recipe', 'loose', 1, **recipe)
        s.send('mix.produce', 'fraction', 1, recipe='loose')
        denied = s.send('mix.release-batch', 'fraction', 1, expect=defective('NO_HEAT_CAPACITY'))
        self.assertIn('NO_DRY_AGGREGATE', denied['reasons'])
        self.assertIn('NO_BINDER', denied['reasons'])
        s.send('mix.charge', 'fraction', 1, id='add', lines=[
            dict(kind='aggregate_bin', source='A', mass=2, moisture=2500, temperature=1600),
            dict(kind='binder_lot', source='D', mass=1, temperature=1600)])
        result = s.send('mix.release-batch', 'fraction', 1)
        self.assertEqual(store.fraction(result['detail']['mass']), Fraction(5, 2))
        paving(s)
        unload(s, 'fraction', 2, mass=2)
        self.assertEqual(store.fraction(s.show('batch', 'fraction')['remaining']), Fraction(1, 2))
        self.assertEqual(store.exact(Fraction(-1, 200))['display'], '-0.01')

    def test_rule_isolation_and_idempotency(self):
        s = self.s
        plant(s, 1)
        s.send('mix.produce', 'old', 1, recipe='R')
        new = s.store.get('recipe_version', 'R', ordered=False)
        new['temperature'] = [1541, 1600]
        s.send('mix.publish-recipe', 'R2', 2, **new)
        _, event, _, receipt = s.last
        external_event = dict(event, data=dict(new, binder_ratio=['18/200', '22/200']))
        self.assertEqual(execute(s.store, 'mix', 'publish-recipe', external_event), receipt)
        conflict = execute(s.store, 'mix', 'publish-recipe', dict(event, minute=3))
        self.assertEqual(conflict['reasons'], ['EVENT_CONFLICT'])
        s.send('mix.publish-recipe', 'R', 2, expect=rejected('DUPLICATE_OBJECT'), **new)
        batch(s, 'standard', 2, 1)
        s.send('mix.produce', 'strict', 2, recipe='R2')
        lines = s.show('batch', 'standard')['charges'][0]['lines']
        inputs = [{k: v for k, v in line.items() if k in ('kind', 'source', 'mass', 'temperature', 'moisture')}
                  for line in lines]
        s.send('mix.charge', 'old', 3, id='old-charge', lines=inputs)
        s.send('mix.charge', 'strict', 3, id='new-charge', lines=inputs)
        s.send('mix.release-batch', 'old', 3)
        s.send('mix.release-batch', 'strict', 3, expect=defective('BATCH_TEMPERATURE'))
        s.store.initialize()
        self.assertEqual(s.show('batch', 'old')['recipe'], 'R')

    def test_position_temperature_and_minute_watermarks(self):
        s = self.s
        paving(s, two=True)
        external(s, 'outside', mass=50000)
        unload(s, 'outside', 10, 'ab')
        for minute in (10, 20):
            s.send('strip.compact', 'road', minute, generation=1, cell='a', id=f'p{minute}')
        report = query.show(s.store, 'cell', 'road', 'a', minute=20)
        self.assertEqual(report['roller_window'], {'interval': [10, 21], 'remaining': 1})
        s.send('strip.compact', 'road', 19, generation=1, cell='a', id='back', expect=rejected('OUT_OF_ORDER'))
        s.send('strip.compact', 'road', 21, generation=1, cell='a', id='late', expect=defective('ROLLER_TOO_COLD'))
        s.send('strip.compact', 'road', 10, generation=1, cell='b', id='independent')
        for cid, x, why in [('a', 1000, 'CORE_OUTSIDE_CELL'), ('b', 1000, None)]:
            s.send('strip.core', 'road', 30, generation=1, cell=cid, id='boundary', x=x, y=0,
                   density=9600, expect=rejected(why) if why else None)

    def test_cure_gaps_overlap_and_expiration(self):
        s = self.s
        joint_rules(s)
        s.send('joint.publish-sealant', 'short', 0, temperature=[0, 300], strain='1/5', life=14)
        s.send('joint.sealant-batch', 'short', 0, spec='short', volume=5000)
        open_seam(s, 0)
        prepare(s, 10)
        seal(s, 14, gel='short', expect=rejected('SEALANT_EXPIRED'))
        seal(s, 14, volume=5500)
        seam(s, 'cure', 17, start=14, end=17, temperature=220)
        seam(s, 'cure', 18, start=16, end=18, temperature=200, expect=rejected('CURE_OVERLAP'))
        seam(s, 'cure', 22, start=21, end=22, temperature=160)
        receipt = seam(s, 'finish', 22, expect=rejected('CURE_INCOMPLETE'))
        self.assertEqual(receipt['detail']['remaining'], 1)
        seam(s, 'cure', 23, start=22, end=23, temperature=160)
        seam(s, 'finish', 23, retry=receipt['event_id'])

    def allocation(self, event_id, cell):
        return dict(event_id=event_id, object='road', minute=10,
                    data=dict(id=event_id, batch='outside', mass=25000, temperature=1500,
                              allocations=[dict(cell=cell, generation=1, mass=25000)]))

    def test_midtransaction_failure_and_original_key_retry(self):
        s = self.s
        paving(s)
        external(s, 'outside')
        event = self.allocation('retry-same-key', 'a')
        s.store.db.execute('''CREATE TEMP TRIGGER fail_stock BEFORE UPDATE ON mix_batch
                            BEGIN SELECT RAISE(ABORT,'injected failure'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            execute(s.store, 'strip', 'unload', event)
        self.assertIsNone(s.store.receipt(event['event_id']))
        self.assertEqual(s.show('cell', 'road', 'a')['state'], 'awaiting-unload')
        self.assertEqual(s.show('strip', 'road')['unloads'], [])
        self.assertEqual(store.fraction(s.show('batch', 'outside')['remaining']), 25000)
        s.store.db.execute('DROP TRIGGER fail_stock')
        self.assertEqual(execute(s.store, 'strip', 'unload', event)['result'], 'accepted')
        self.assertEqual(store.fraction(s.show('batch', 'outside')['remaining']), 0)

    def test_two_connections_compete_for_tail(self):
        s = self.s
        paving(s, two=True)
        external(s, 'outside')
        start = Barrier(2)

        def attempt(cid):
            with store.Store(s.path) as independent:
                start.wait(timeout=10)
                return execute(independent, 'strip', 'unload', self.allocation(f'worker-{cid}', cid))

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(attempt, 'ab'))
        self.assertCountEqual([r['result'] for r in results], ['accepted', 'rejected'])
        self.assertIn(['INSUFFICIENT_BATCH'], [r['reasons'] for r in results])
        self.assertEqual(store.fraction(s.show('batch', 'outside')['remaining']), 0)
        self.assertEqual(len(s.show('strip', 'road')['unloads']), 1)

    def test_rejection_replay_does_not_change_when_repaired(self):
        s = self.s
        paving(s)
        event = self.allocation('missing', 'a')
        refused = execute(s.store, 'strip', 'unload', event)
        external(s, 'outside')
        self.assertEqual(execute(s.store, 'strip', 'unload', event), refused)
        result = execute(s.store, 'strip', 'unload', dict(event, event_id='new', retry_of='missing'))
        self.assertEqual(result['result'], 'accepted')
        self.assertEqual(store.fraction(s.show('batch', 'outside')['remaining']), 0)

    def test_failed_commit_rolls_back_cross_ledger_entries(self):
        s = self.s
        paving(s)
        external(s, 'outside')
        event = self.allocation('deferred-failure', 'a')
        s.store.db.execute('CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY)')
        s.store.db.execute('''CREATE TEMP TABLE child (id INTEGER REFERENCES parent(id)
                            DEFERRABLE INITIALLY DEFERRED)''')
        s.store.db.execute("""CREATE TEMP TRIGGER fail_commit AFTER UPDATE ON events
                            WHEN NEW.event_id = 'deferred-failure'
                            BEGIN INSERT INTO child VALUES (42); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            execute(s.store, 'strip', 'unload', event)
        self.assertIsNone(s.store.receipt(event['event_id']))
        self.assertEqual(s.show('strip', 'road')['unloads'], [])
        self.assertEqual(store.fraction(s.show('batch', 'outside')['remaining']), 25000)
        s.store.db.execute('DROP TRIGGER fail_commit')
        self.assertEqual(execute(s.store, 'strip', 'unload', event)['result'], 'accepted')

    def test_completed_section_can_require_refit_and_cannot_clear_by_observation(self):
        s = self.s
        joint_rules(s)
        open_seam(s, 0)
        prepare(s, 10)
        seal(s, 14)
        seam(s, 'cure', 19, start=14, end=19, temperature=200)
        seam(s, 'finish', 19)
        seam(s, 'thermal', 20, targets=[179, 221], expect=defective('STRAIN_EXCEEDED'))
        seam(s, 'thermal', 21, targets=[180, 220])
        report = s.show('section', 'seam', 'x')
        self.assertEqual(report['state'], 'refit-required')
        self.assertEqual(len(report['finish_decision_history']), 1)
        self.assertEqual(report['placed_volume'], 5000)
        self.assertEqual(s.show('sealant', 'standard')['remaining'], 25000)
