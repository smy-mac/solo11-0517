import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pave import query, roller
from pave.demo import Scenario, rejected
from pave.service import execute


class RollerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='pave-roller-')
        self.addCleanup(directory.cleanup)
        self.s = Scenario(Path(directory.name) / 'roller.sqlite')
        self.addCleanup(self.s.store.db.close)

    def send(self, command, obj, at, **data):
        return self.s.send(command, obj, at, **data)

    def rule(self, identity='P', **overrides):
        data = dict(density='5/2', thickness=[10, 15], cooling=10,
                    roller_temperature=[1400, 1500], initial=9000, increment=200,
                    prediction_min=9200, core_min=9600, cool_max=1300)
        data.update(overrides)
        self.send('strip.publish-rule', identity, 0, **data)

    def open_strip(self, strip, cells, rule='P'):
        rects = {'a': [0, 0, 1000, 1000], 'b': [1000, 0, 2000, 1000],
                 'c': [2000, 0, 3000, 1000]}
        rects.update({f'c{i}': [i * 1000, 0, (i + 1) * 1000, 1000] for i in range(9)})
        self.send('strip.open', strip, 0, rule=rule,
                  cells=[dict(id=cid, rect=rects[cid]) for cid in cells])

    def supply(self, cells, temperatures, strip='road', at=0, mass=25000):
        pot = 'pot-' + strip
        self.send('strip.external-batch', pot, at, mass=mass * len(cells),
                  temperature=max(temperatures), proof='训练外供证明')
        for cid, temp in zip(cells, temperatures):
            event = dict(event_id=f'unload-{strip}-{cid}', object=strip, minute=at,
                         data=dict(id=f'unload-{strip}-{cid}', batch=pot, mass=mass,
                                   temperature=temp,
                                   allocations=[dict(cell=cid, generation=1, mass=mass)]))
            receipt = execute(self.s.store, 'strip', 'unload', event)
            self.assertEqual(receipt['result'], 'accepted', receipt)

    def coordinate_ledger(self):
        # Cooling 15/minute turns the unload temperatures into the half-open
        # windows [0,7), [1,8), [4,11): latest valid completion minutes 6, 7, 10.
        self.rule(identity='P', cooling=15)
        self.open_strip('road', ['a', 'b', 'c'])
        self.supply(['a', 'b', 'c'], [1500, 1510, 1540])

    def compact(self, shift, cid, auth, *, strip='road', event_id=None, version=None):
        return self.send('strip.compact', strip, auth['end'], generation=1,
                         cell=cid, id=event_id or f'pass-{shift}-{cid}-{auth["seq"]}',
                         shift=shift, version=version if version is not None else self.version_of(shift),
                         start=auth['start'], end=auth['end'])

    def version_of(self, shift):
        return query.show(self.s.store, 'shift', shift)['version']

    def test_coordinate_shift_issues_executable_table(self):
        self.coordinate_ledger()
        receipt = self.send('roller.open-shift', 'shift-1', 0, roller='R1', strip='road',
                            start='O', start_minute=0,
                            points=[dict(id='O', coordinate=0), dict(id='A', coordinate=4),
                                    dict(id='B', coordinate=1), dict(id='C', coordinate=2)],
                            cells=[dict(cell='a', generation=1, point='A', duration=1),
                                   dict(cell='b', generation=1, point='B', duration=1),
                                   dict(cell='c', generation=1, point='C', duration=1)])
        table = [(item['cell'], item['start'], item['end']) for item in receipt['detail']['authorizations']]
        # Robust recognises that doing A second (rather than the quicker C)
        # leaves slack for a stoppage after the opening B pass, so it issues
        # the foreman's B, A, C table with completion minutes 2, 6, 9.
        self.assertEqual(table, [('b', 1, 2), ('a', 5, 6), ('c', 8, 9)])
        self.assertEqual(receipt['detail']['finish'], 9)
        self.assertEqual(receipt['detail']['slack'], 0)
        # The same B, A, C order is feasible under the original window ruling.
        travel = {(p, q): abs(x - y) for p, x in zip('OABC', (0, 4, 1, 2))
                  for q, y in zip('OABC', (0, 4, 1, 2))}
        point_of = {0: 'A', 1: 'B', 2: 'C'}
        durations = {0: 1, 1: 1, 2: 1}
        bounds = {0: (0, 6), 1: (0, 7), 2: (0, 10)}
        self.assertTrue(roller.feasible(0, 'O', [1, 0, 2], travel, point_of, durations, bounds))
        issued = roller.materialize(0, 'O', [1, 0, 2], travel, point_of, durations, bounds)
        self.assertEqual([step['end'] for step in issued], [2, 6, 9])
        view = query.show(self.s.store, 'shift', 'shift-1')
        self.assertEqual(view['state'], 'active')
        self.assertEqual(len(view['open_passes']), 3)
        # Greedily chasing the earliest deadline first (A then B) misses B's window.
        self.assertFalse(roller.feasible(0, 'O', [0, 1, 2], travel, point_of, durations, bounds))

    def test_infeasible_shift_is_rejected_without_occupying_machine_or_cells(self):
        # Independent ledger: one degree above the hot bound cooling 105/minute
        # collapses the window to the empty interval [1, 1).
        self.rule(identity='Q', cooling=105)
        self.open_strip('sealed', ['a', 'b', 'c'], rule='Q')
        self.supply(['a', 'b', 'c'], [1501, 1501, 1501], strip='sealed')
        self.assertEqual(
            query.show(self.s.store, 'cell', 'sealed', 'b')['roller_window']['interval'], [])
        event = dict(event_id='impossible', object='shift-x', minute=0,
                     data=dict(roller='R1', strip='sealed', start='O', start_minute=0,
                               points=[dict(id='O', coordinate=0), dict(id='A', coordinate=4),
                                       dict(id='B', coordinate=1), dict(id='C', coordinate=2)],
                               cells=[dict(cell='a', generation=1, point='A', duration=1),
                                      dict(cell='b', generation=1, point='B', duration=1),
                                      dict(cell='c', generation=1, point='C', duration=1)]))
        receipt = execute(self.s.store, 'roller', 'open-shift', event)
        self.assertEqual(receipt['result'], 'rejected')
        # The refusal carries the original window verdict, and nothing is booked.
        self.assertTrue(set(receipt['reasons']) & {'NO_ROLLER_WINDOW', 'WINDOW_MISSED'})
        self.assertEqual(self.s.store.all('roller_shift'), [])
        self.assertEqual(self.s.store.history('roller_plan', roller.shift_key('shift-x')), [])
        # Nothing is occupied: the same roller can open a feasible shift afterwards.
        self.rule(identity='P2')
        self.open_strip('loose', ['a'], rule='P2')
        self.supply(['a'], [1500], strip='loose')
        ok = self.send('roller.open-shift', 'shift-ok', 0, roller='R1', strip='loose',
                       start='O', start_minute=0,
                       points=[dict(id='O', coordinate=0), dict(id='A', coordinate=1)],
                       cells=[dict(cell='a', generation=1, point='A', duration=1)])
        self.assertEqual(ok['result'], 'accepted')

    def build_two_cell(self, strip='road', temps=(1460, 1480), policy='robust'):
        self.rule()
        self.open_strip(strip, ['a', 'b'])
        self.supply(['a', 'b'], list(temps), strip=strip)
        matrix = []
        for source, distances in (('O', {'O': 0, 'A': 2, 'B': 1}),
                                  ('A', {'O': 2, 'A': 0, 'B': 2}),
                                  ('B', {'O': 1, 'A': 2, 'B': 0})):
            for target, minutes in distances.items():
                matrix.append(dict(**{'from': source, 'to': target, 'minutes': minutes}))
        return self.send('roller.open-shift', 'shift-' + strip, 0, roller='R1', strip=strip,
                         start='O', start_minute=0, travel=matrix, policy=policy,
                         cells=[dict(cell='a', generation=1, point='A', duration=1),
                                dict(cell='b', generation=1, point='B', duration=1)])

    def test_robust_table_prefers_surviving_the_two_minute_downtime(self):
        receipt = self.build_two_cell()
        table = [(item['cell'], item['start'], item['end']) for item in receipt['detail']['authorizations']]
        self.assertEqual(table, [('a', 2, 3), ('b', 5, 6)])
        self.assertEqual(receipt['detail']['finish'], 6)
        self.assertEqual(receipt['detail']['slack'], 2)
        first = receipt['detail']['authorizations'][0]
        first_receipt = self.compact('shift-road', 'a', first)
        self.assertTrue(first_receipt['detail']['effective'])
        down = self.send('roller.downtime', 'shift-road', 3, id='stop-1', start=3, minutes=2)
        self.assertEqual(down['detail']['end'], 5)
        view = query.show(self.s.store, 'shift', 'shift-road')
        self.assertEqual(view['state'], 'awaiting-continuation')
        self.assertTrue(all(auth['state'] == 'invalidated' for auth in view['authorizations'][1:]))
        continuation = self.send('roller.continue', 'shift-road', 5)
        self.assertEqual(continuation['detail']['version'], 2)
        new_auth = continuation['detail']['authorizations'][0]
        self.assertEqual((new_auth['cell'], new_auth['start'], new_auth['end']), ('b', 7, 8))
        # The continuation never moves the roller back to O or replays the first pass.
        self.assertEqual(continuation['detail']['resumed_from'], 'A')
        second = self.compact('shift-road', 'b', new_auth)
        self.assertTrue(second['detail']['effective'])
        self.assertEqual(query.show(self.s.store, 'shift', 'shift-road')['state'], 'completed')
        # Cores and handovers now pass on both cells.
        for cid, x in (('a', 10), ('b', 1010)):
            self.send('strip.core', 'road', 20, generation=1, cell=cid, id=f'core-{cid}',
                      x=x, y=10, density=9600)
            handover = self.send('strip.handover', 'road', 20, generation=1, cell=cid)
            self.assertEqual(handover['reasons'], [])

    def test_earliest_table_finishes_sooner_but_loses_a_window_after_downtime(self):
        receipt = self.build_two_cell(strip='early', policy='earliest')
        table = [(item['cell'], item['start'], item['end']) for item in receipt['detail']['authorizations']]
        self.assertEqual(table, [('b', 1, 2), ('a', 4, 5)])
        self.assertEqual(receipt['detail']['finish'], 5)
        # Only a one-minute stoppage still fits; the two-minute stoppage loses A.
        self.assertEqual(receipt['detail']['slack'], 1)
        first = receipt['detail']['authorizations'][0]
        self.compact('shift-early', 'b', first, strip='early')
        self.send('roller.downtime', 'shift-early', 2, id='stop-1', start=2, minutes=2)
        refused = self.send('roller.continue', 'shift-early', 4,
                            expect=rejected('WINDOW_MISSED'))
        self.assertEqual([item['cell'] for item in refused['detail']['losses']], ['a'])
        view = query.show(self.s.store, 'shift', 'shift-early')
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['continuation_rejections'][0]['reasons'], ['WINDOW_MISSED'])
        # The finished cell hands over normally; the other is blocked on prediction.
        self.send('strip.core', 'early', 20, generation=1, cell='b', id='core-b',
                  x=1010, y=10, density=9600)
        self.send('strip.handover', 'early', 20, generation=1, cell='b')
        self.send('strip.core', 'early', 20, generation=1, cell='a', id='core-a',
                  x=10, y=10, density=9600)
        blocked = self.send('strip.handover', 'early', 20, generation=1, cell='a',
                            expect=rejected('PREDICTED_DENSITY_LOW'))
        self.assertNotIn('CORE_DENSITY_LOW', blocked['reasons'])

    def test_robust_table_also_reports_loss_when_downtime_exceeds_its_slack(self):
        receipt = self.build_two_cell(strip='long')
        first = receipt['detail']['authorizations'][0]
        self.compact('shift-long', 'a', first, strip='long')
        self.send('roller.downtime', 'shift-long', 3, id='stop-long', start=3, minutes=3)
        refused = self.send('roller.continue', 'shift-long', 6,
                            expect=rejected('WINDOW_MISSED'))
        self.assertEqual(refused['detail']['losses'][0]['cell'], 'b')

    def test_compaction_is_blocked_while_awaiting_continuation_and_downtime_guards(self):
        receipt = self.build_two_cell(strip='held')
        first = receipt['detail']['authorizations'][0]
        self.compact('shift-held', 'a', first, strip='held')
        # Downtime must start exactly where the first pass actually stopped.
        bad = execute(self.s.store, 'roller', 'downtime',
                      dict(event_id='bad-stop', object='shift-held', minute=3,
                           data=dict(id='bad-stop', start=2, minutes=2)))
        self.assertEqual(bad['reasons'], ['DOWNTIME_POSITION'])
        self.send('roller.downtime', 'shift-held', 3, id='stop-held', start=3, minutes=2)
        view = query.show(self.s.store, 'shift', 'shift-held')
        self.assertEqual(view['state'], 'awaiting-continuation')
        # The invalidated authorisations cannot be compacted against.
        stale_pass = execute(self.s.store, 'strip', 'compact',
                             dict(event_id='late-pass', object='held', minute=6, generation=1,
                                  data=dict(cell='b', id='late-pass', shift='shift-held',
                                            version=1, start=5, end=6)))
        self.assertEqual(stale_pass['reasons'], ['SHIFT_NOT_ACTIVE'])
        # A second downtime starting at the same stop minute overlaps the first.
        overlap = execute(self.s.store, 'roller', 'downtime',
                          dict(event_id='stop-overlap', object='shift-held', minute=3,
                               data=dict(id='stop-overlap', start=3, minutes=1)))
        self.assertEqual(overlap['reasons'], ['DOWNTIME_OVERLAP'])
        # Continuation cannot be requested twice against the same continuation state.
        self.send('roller.continue', 'shift-held', 5)
        again = execute(self.s.store, 'roller', 'continue',
                        dict(event_id='again', object='shift-held', minute=5, data={}))
        self.assertEqual(again['reasons'], ['CONTINUATION_NOT_DUE'])

    def test_compaction_guards_and_event_replay(self):
        receipt = self.build_two_cell(strip='guard')
        first = receipt['detail']['authorizations'][0]
        shift_id = 'shift-guard'
        # Missing schedule fields on a managed cell.
        bare = dict(event_id='bare', object='guard', minute=first['end'],
                    generation=1, data=dict(cell='a', id='bare'))
        self.assertEqual(execute(self.s.store, 'strip', 'compact', bare)['reasons'],
                         ['SCHEDULE_FIELDS_REQUIRED'])
        # Referencing an old plan version cannot register another pass.
        stale = dict(event_id='stale', object='guard', minute=first['end'], generation=1,
                     data=dict(cell='a', id='stale', shift=shift_id, version=99,
                               start=first['start'], end=first['end']))
        self.assertEqual(execute(self.s.store, 'strip', 'compact', stale)['reasons'],
                         ['STALE_PLAN_VERSION'])
        # A second event occupying the same machine minutes is rejected.
        overlap = dict(event_id='overlap', object='guard', minute=first['end'] + 1,
                       generation=1,
                       data=dict(cell='a', id='overlap', shift=shift_id,
                                 version=receipt['detail']['version'],
                                 start=first['start'], end=first['end'] + 1))
        self.assertEqual(execute(self.s.store, 'strip', 'compact', overlap)['reasons'],
                         ['PASS_NOT_AUTHORISED'])
        # The authorised pass is committed together with the original roller_pass record.
        accepted = self.compact(shift_id, 'a', first, strip='guard')
        cell = query.show(self.s.store, 'cell', 'guard', 'a')
        self.assertEqual(cell['effective_passes'], 1)
        self.assertEqual(len(cell['roller_pass_history']), 1)
        self.assertEqual(cell['roller_pass_history'][0]['plan_version'], 1)
        # Replaying the original compaction and downtime events returns the same receipts.
        _, compact_event, _, compact_receipt = self.s.last
        self.assertEqual(execute(self.s.store, 'strip', 'compact', compact_event), compact_receipt)
        down_event = dict(event_id='stop-replay', object=shift_id, minute=first['end'],
                          data=dict(id='stop-replay', start=first['end'], minutes=2))
        down_receipt = execute(self.s.store, 'roller', 'downtime', down_event)
        self.assertEqual(down_receipt['result'], 'accepted')
        self.assertEqual(execute(self.s.store, 'roller', 'downtime', down_event), down_receipt)
        self.assertEqual(len(query.show(self.s.store, 'shift', shift_id)['downtime_history']), 1)
        cell = query.show(self.s.store, 'cell', 'guard', 'a')
        self.assertEqual(cell['effective_passes'], 1)
        continuation = execute(self.s.store, 'roller', 'continue',
                               dict(event_id='cont', object=shift_id, minute=first['end'] + 2,
                                    data={}))
        self.assertEqual(continuation['result'], 'accepted')
        self.assertEqual((continuation['detail']['authorizations'][0]['cell'],
                          continuation['detail']['authorizations'][0]['end']), ('b', 8))

    def test_unmanaged_cells_keep_reporting_without_a_schedule(self):
        self.rule()
        self.open_strip('free', ['a'])
        self.supply(['a'], [1500], strip='free')
        receipt = self.send('strip.compact', 'free', 2, generation=1, cell='a', id='free-pass')
        self.assertTrue(receipt['detail']['effective'])
        cell = query.show(self.s.store, 'cell', 'free', 'a')
        self.assertEqual(cell['effective_passes'], 1)
        self.assertNotIn('shift', receipt['detail'])

    def test_shift_caps_and_split_passes(self):
        self.rule(prediction_min=9800)
        cells = ['a', 'b']
        self.open_strip('split', cells)
        self.supply(cells, [1500, 1500], strip='split')
        # Each cell owes four passes: eight passes total, under the twelve-pass cap.
        receipt = self.send(
            'roller.open-shift', 'shift-split', 0, roller='R1', strip='split',
            start='O', start_minute=0,
            travel=[dict(**{'from': p, 'to': q, 'minutes': 0 if p == q else 1})
                    for p in ('O', 'A', 'B') for q in ('O', 'A', 'B')],
            cells=[dict(cell='a', generation=1, point='A', duration=1),
                   dict(cell='b', generation=1, point='B', duration=1)])
        sequence = [item['cell'] for item in receipt['detail']['authorizations']]
        self.assertEqual(len(sequence), 8)
        self.assertEqual(sorted(sequence), ['a'] * 4 + ['b'] * 4)
        self.assertTrue(all(item['end'] <= 11 for item in receipt['detail']['authorizations']))
        # Passes of one cell may be split apart, and every completion lands in-window.
        window = query.show(self.s.store, 'cell', 'split', 'a')['roller_window']['interval']
        for auth in receipt['detail']['authorizations']:
            self.assertGreaterEqual(auth['end'], window[0])
            self.assertLess(auth['end'], window[1])

    def test_caps_reject_oversized_shifts(self):
        self.rule(prediction_min=10000)
        self.open_strip('wide', [f'c{i}' for i in range(9)])
        cells = [f'c{i}' for i in range(9)]
        self.supply(cells, [1500] * 9, strip='wide')
        event = dict(event_id='too-many', object='shift-wide', minute=0,
                     data=dict(roller='R1', strip='wide', start='O', start_minute=0,
                               points=[dict(id='O', coordinate=0)] +
                               [dict(id=f'P{i}', coordinate=i + 1) for i in range(9)],
                               cells=[dict(cell=cid, generation=1, point=f'P{i}', duration=1)
                                      for i, cid in enumerate(cells)]))
        refused = execute(self.s.store, 'roller', 'open-shift', event)
        self.assertEqual(refused['result'], 'rejected')
        self.assertEqual(refused['reasons'], ['SHIFT_TOO_MANY_CELLS'])
        self.assertEqual(self.s.store.all('roller_shift'), [])
        # The twelve-pass cap binds within eight cells at five passes each.
        self.rule(identity='P8', prediction_min=10000, cooling=1)
        self.open_strip('deep', [f'c{i}' for i in range(8)], rule='P8')
        deep = [f'c{i}' for i in range(8)]
        self.supply(deep, [1500] * 8, strip='deep')
        event['event_id'] = 'too-many-passes'
        event['object'] = 'shift-deep'
        event['data'].update(strip='deep',
                             points=[dict(id='O', coordinate=0)] +
                             [dict(id=f'P{i}', coordinate=i + 1) for i in range(8)],
                             cells=[dict(cell=cid, generation=1, point=f'P{i}', duration=1)
                                    for i, cid in enumerate(deep)])
        refused = execute(self.s.store, 'roller', 'open-shift', event)
        self.assertEqual(refused['reasons'], ['SHIFT_TOO_MANY_PASSES'])
