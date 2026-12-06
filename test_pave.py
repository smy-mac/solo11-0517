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

    # -- isolation handover orders ---------------------------------------------

    def pave(self, cells, at=0):
        s = self.s
        s.send('strip.publish-rule', 'P', at, density='5/2', thickness=[10, 15], cooling=10,
               roller_temperature=[1400, 1500], initial=9000, increment=200,
               prediction_min=9600, core_min=9600, cool_max=1300)
        s.send('strip.open', 'road', at, rule='P', cells=[
            dict(id=cid, rect=rect) for cid, rect in cells.items()])
        masses = {cid: (rect[2] - rect[0]) * (rect[3] - rect[1]) * 3 // 100
                  for cid, rect in cells.items()}
        total = sum(masses.values())
        external(s, 'outside', at, mass=total)
        s.send('strip.unload', 'road', 10, id='u', batch='outside', mass=total,
               temperature=1500,
               allocations=[dict(cell=cid, generation=1, mass=mass)
                            for cid, mass in masses.items()])
        for cid, (x0, y0, _, _) in cells.items():
            for index, offset in enumerate((0, 5, 10)):
                s.send('strip.compact', 'road', 10 + offset, generation=1, cell=cid,
                       id=f'p{index}')
            s.send('strip.core', 'road', 30, generation=1, cell=cid, id='core',
                   x=x0 + 1, y=y0 + 1, density=9600)
            s.send('strip.handover', 'road', 30, generation=1, cell=cid)
        return masses

    def open_edge(self, joint_id, cell, side, neighbors, at, sections):
        s = self.s
        return s.send('joint.open', joint_id, at, rule='J', source=dict(
            strip='road', cell=cell, edge=side, neighbors=neighbors),
            sections=[dict(id=section_id, span=span, reference_cell=cell)
                      for section_id, span in sections])

    def complete(self, joint_id, section_id, length, at, generation=1):
        s = self.s
        s.send('joint.cut', joint_id, at, section=section_id, generation=generation,
               id=f'cut-{joint_id}-{section_id}-{generation}', length=length, width=10, depth=5)
        s.send('joint.prep', joint_id, at, section=section_id, generation=generation,
               action='clean')
        s.send('joint.prep', joint_id, at + 1, section=section_id, generation=generation,
               action='dry')
        s.send('joint.seal', joint_id, at + 2, section=section_id, generation=generation,
               batch='standard', volume=50 * length, substrate_temperature=200,
               temperature=200)
        s.send('joint.cure', joint_id, at + 5, section=section_id, generation=generation,
               start=at + 3, end=at + 5, temperature=200)
        s.send('joint.cure', joint_id, at + 8, section=section_id, generation=generation,
               start=at + 5, end=at + 8, temperature=160)
        return s.send('joint.finish', joint_id, at + 8, section=section_id,
                      generation=generation)

    def isolate(self, order, at, water, protected, limit, **extra):
        s = self.s
        rect = extra.pop('rect', [0, 0, 20, 20])
        return s.send('isolation.isolate', order, at, strip='road', rect=rect,
                      water_cell=water, protected_cell=protected,
                      max_sections=limit, **extra)

    def test_three_cell_isolation_signs_only_when_gap_closed(self):
        s = self.s
        joint_rules(s)
        self.pave({'a': [0, 0, 10, 20], 'b': [10, 0, 20, 10],
                   'c': [10, 10, 20, 20]})
        self.open_edge('ac', 'a', 'right', ['c'], 40, [('ac', [10, 20])])
        self.open_edge('ab', 'a', 'right', ['b'], 40, [('ab1', [0, 4])])
        self.open_edge('bc', 'b', 'left', ['a'], 40, [('ab2', [4, 9]), ('ab3', [9, 10])])
        self.complete('ac', 'ac', 10, 41)
        denied = self.isolate('order', 60, 'a', 'c', 4, expect=rejected('WATER_PATH'))
        self.assertIn(['a', 'b', 'c'], [denied['detail']['water_path']])
        self.assertIn(['a', 'b'], [edge['cells'] for edge in denied['detail']['open_edges']])
        self.assertIn(['b', 'c'], [edge['cells'] for edge in denied['detail']['open_edges']])
        self.complete('ab', 'ab1', 4, 61)
        self.complete('bc', 'ab2', 5, 62)
        self.isolate('order', 80, 'a', 'c', 4, expect=rejected('WATER_PATH'))
        self.complete('bc', 'ab3', 1, 81)
        issued = self.isolate('order', 100, 'a', 'c', 4)
        self.assertEqual(issued['result'], 'accepted')
        detail = issued['detail']
        self.assertEqual(detail['selected'], 4)
        self.assertEqual(detail['available'], 4)
        self.assertEqual(detail['barriers'], 0)
        self.assertIn(['a', 'b'], [edge['cells'] for edge in detail['blocked_edges']])
        self.assertNotIn(['b', 'c'], [edge['cells'] for edge in detail['blocked_edges']])
        report = s.show('isolation', 'order')
        self.assertEqual(report['state'], 'active')
        self.assertEqual(sorted(segment['section'] for segment in report['reviewed']),
                         ['ab1', 'ab2', 'ab3', 'ac'])
        for segment in report['reviewed']:
            self.assertIn(segment['generation'], (1,))
            self.assertEqual(segment['cells'], ['a', 'b'] if segment['section'] != 'ac' else ['a', 'c'])
        self.assertTrue(all(segment['single_exit'] is False for segment in report['reviewed']))
        self.assertEqual([review['decision'] for review in report['reviews']], ['issued'])

    def test_independent_substrate_cannot_fill_interior_gap(self):
        s = self.s
        joint_rules(s)
        self.pave({'a': [0, 0, 10, 10], 'b': [10, 0, 20, 10]})
        self.open_edge('ab', 'a', 'right', ['b'], 40, [('ab1', [0, 4])])
        s.send('joint.substrate', 'old', 40, grid_length=1000, edge_length=1000,
               temperature=200, proof='既有基面证明')
        s.send('joint.open', 'foreign', 40, source=dict(substrate='old'), rule='J', sections=[
            dict(id='rest', span=[4, 10])])
        self.complete('ab', 'ab1', 4, 41)
        self.complete('foreign', 'rest', 6, 42)
        refused = s.send('isolation.isolate', 'order', 60, strip='road', rect=[0, 0, 20, 10],
                         water_cell='a', protected_cell='b', max_sections=2,
                         expect=rejected('WATER_PATH'))
        self.assertEqual([(segment['joint'], segment['section'])
                          for segment in refused['detail']['available_sections']],
                         [('ab', 'ab1')])

    def test_straight_strip_recommends_robust_selection_and_refit_chain(self):
        s = self.s
        joint_rules(s)
        rects = {'a': [0, 0, 10, 10], 'b': [10, 0, 20, 10],
                 'c': [20, 0, 30, 10], 'd': [30, 0, 40, 10]}
        self.pave(rects)
        self.open_edge('ab', 'a', 'right', ['b'], 40, [('ab', [0, 10])])
        self.open_edge('bcd', 'b', 'right', ['c'], 40, [('bc1', [0, 4]), ('bc2', [4, 10])])
        self.open_edge('cd', 'c', 'right', ['d'], 40, [('cd1', [0, 4]), ('cd2', [4, 10])])
        self.complete('ab', 'ab', 10, 41)
        self.complete('bcd', 'bc1', 4, 42)
        self.complete('bcd', 'bc2', 6, 43)
        self.complete('cd', 'cd1', 4, 44)
        self.complete('cd', 'cd2', 6, 45)
        issued = s.send('isolation.isolate', 'order', 60, strip='road',
                        rect=[0, 0, 40, 10], water_cell='a', protected_cell='d',
                        max_sections=3)
        detail = issued['detail']
        self.assertTrue(detail['barriers'] >= 2)
        self.assertEqual(detail['selected'], 3)
        self.assertEqual([segment['section'] for segment in detail['sections']],
                         ['ab', 'bc1', 'bc2'])
        self.assertIn(['a', 'b'], [edge['cells'] for edge in detail['blocked_edges']])
        self.assertIn(['b', 'c'], [edge['cells'] for edge in detail['blocked_edges']])
        self.assertNotIn(['c', 'd'], [edge['cells'] for edge in detail['blocked_edges']])
        self.assertEqual([segment['single_exit'] for segment in detail['sections']],
                         [True, True, True])
        s.send('joint.thermal', 'ab', 100, section='ab', generation=1,
               targets=[2400, 2600], expect=defective('STRAIN_EXCEEDED'))
        report = s.show('isolation', 'order')
        self.assertEqual(report['state'], 'active')
        self.assertEqual([segment['section'] for segment in report['reviewed']], ['bc1', 'bc2'])
        self.assertEqual([review['decision'] for review in report['reviews']],
                         ['issued', 'retained'])
        s.send('joint.thermal', 'bcd', 110, section='bc1', generation=1,
               targets=[2400, 2600], expect=defective('STRAIN_EXCEEDED'))
        report = s.show('isolation', 'order')
        self.assertEqual(report['state'], 'paused')
        self.assertEqual(report['pause']['reasons'], ['ISOLATION_LOST'])
        self.assertEqual([segment['section'] for segment in report['pause']['removed_sections']],
                         ['bc1'])
        self.assertEqual(s.show('section', 'cd', 'cd1')['state'], 'complete')
        self.assertEqual(s.show('section', 'cd', 'cd2')['state'], 'complete')
        # A good measurement never revives a paused order, and replaying the
        # original observation does not record another handover change.
        s.send('joint.thermal', 'bcd', 120, section='bc2', generation=1, targets=[180, 220])
        self.assertEqual(s.show('isolation', 'order')['state'], 'paused')
        reviews = len(s.show('isolation', 'order')['reviews'])
        s.reopen_and_replay()
        self.assertEqual(len(s.show('isolation', 'order')['reviews']), reviews)
        self.assertEqual(s.show('isolation', 'order')['state'], 'paused')
        # A fresh generation may be used by a new order, never by the paused one.
        s.send('joint.remove', 'bcd', 130, section='bc1', generation=1, volume=200)
        s.send('joint.thermal', 'bcd', 130, section='bc1', generation=2, targets=[200, 200])
        self.complete('bcd', 'bc1', 4, 131, generation=2)
        self.assertEqual(s.show('isolation', 'order')['state'], 'paused')
        renewed = s.send('isolation.isolate', 'order2', 160, strip='road',
                         rect=[0, 0, 40, 10], water_cell='a', protected_cell='d',
                         max_sections=3)
        self.assertEqual([(segment['section'], segment['generation'])
                          for segment in renewed['detail']['sections'] if segment['section'] == 'bc1'],
                         [('bc1', 2)])
        self.assertEqual(s.show('isolation', 'order2')['state'], 'active')

    def test_review_limit_is_distinct_from_residual_water_path(self):
        s = self.s
        joint_rules(s)
        self.pave({'a': [0, 0, 10, 10], 'b': [10, 0, 20, 10],
                   'c': [0, 10, 10, 20], 'd': [10, 10, 20, 20]})
        self.open_edge('ab', 'b', 'left', ['a'], 40, [('ab1', [0, 4]), ('ab2', [4, 10])])
        self.open_edge('ac', 'a', 'top', ['c'], 40, [('ac1', [0, 4]), ('ac2', [4, 10])])
        for joint_id, section, length, at in (
                ('ab', 'ab1', 4, 41), ('ab', 'ab2', 6, 42),
                ('ac', 'ac1', 4, 43), ('ac', 'ac2', 6, 44)):
            self.complete(joint_id, section, length, at)
        limited = s.send('isolation.isolate', 'order', 80, strip='road',
                         rect=[0, 0, 20, 20], water_cell='a', protected_cell='d',
                         max_sections=3, expect=rejected('REVIEW_LIMIT'))
        self.assertEqual(limited['detail']['required_sections'], 4)
        self.assertEqual(len(limited['detail']['available_sections']), 4)
        granted = s.send('isolation.isolate', 'order', 81, strip='road',
                         rect=[0, 0, 20, 20], water_cell='a', protected_cell='d',
                         max_sections=4)
        self.assertEqual(granted['result'], 'accepted')
        self.assertEqual(granted['detail']['selected'], 4)

    def test_field_must_tile_and_be_handed_over(self):
        s = self.s
        self.pave({'a': [0, 0, 10, 10], 'b': [10, 0, 20, 10]})
        missing = s.send('isolation.isolate', 'order', 40, strip='road',
                         rect=[0, 0, 20, 20], water_cell='a', protected_cell='b',
                         max_sections=1, expect=rejected('FIELD_NOT_COVERED'))
        overlap = s.send('isolation.isolate', 'order', 40, strip='road',
                         rect=[0, 0, 5, 20], water_cell='a', protected_cell='b',
                         max_sections=1, expect=rejected('CELL_OUTSIDE_FIELD'))
        vague = s.send('isolation.isolate', 'order', 40, strip='road',
                       rect=[0, 0, 20, 10], water_cell='a', protected_cell='b',
                       max_sections=1, mode='minimum', expect=rejected('INVALID_INPUT'))
