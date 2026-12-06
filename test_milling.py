import sqlite3
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from pave import query, store
from pave.demo import (Scenario, external, pass_cell, paving, plant,
                       batch, unload)
from pave.service import execute
from pave.store import Store, fraction, key


def build_initial_state(s):
    """Two handed-over cells A=[0,1000)x[0,1000), B=[1000,2000)x[0,1000), with
    a north section (x in 300..500), an east section opened from B using A as the
    thermal reference, and an unsealed bottom section."""
    plant(s, 250)
    paving(s, two=True)
    # Rule matching the required thermal check: width window [8,12], alpha
    # 1/10000, strain cap 1/5.  Handover temperature has cooled to 1300, so the
    # offsets place the initial window at 199/201 (base 200 at sealing time).
    s.send('joint.publish-rule', 'J', 0, width=[8, 12], depth=[4, 6], cleaning_life=5,
           alpha='1/10000', offsets=[-1101, -1099], cure_temperature=[160, 220],
           cure_minutes=5)
    s.send('joint.publish-sealant', 'standard', 0, temperature=[150, 250],
           strain='1/5', life=250)
    s.send('joint.sealant-batch', 'standard', 0, spec='standard', volume=100000)
    for cid in ('a', 'b'):
        batch(s, f'pot-{cid}', 1, 250)
        unload(s, f'pot-{cid}', 10, cid)
        pass_cell(s, cid, 10)
    assert s.show('strip', 'road')['handed_over'] == ['a', 'b']

    # North completed section opened from A's top edge, covering x in [300,500).
    s.send('joint.open', 'north', 30, source=dict(strip='road', cell='a', edge='top'),
           sections=[dict(id='n', span=[300, 500], reference_cell='a')], rule='J')
    s.send('joint.cut', 'north', 31, generation=1, section='n', id='n-cut',
           length=200, width=10, depth=5)
    s.send('joint.prep', 'north', 31, generation=1, section='n', action='clean')
    s.send('joint.prep', 'north', 32, generation=1, section='n', action='dry')
    s.send('joint.seal', 'north', 33, generation=1, section='n', batch='standard',
           volume=10000, substrate_temperature=200, temperature=200)
    for start, end in ((33, 35), (35, 37), (38, 39)):
        s.send('joint.cure', 'north', end, generation=1, section='n',
               start=start, end=end, temperature=200)
    s.send('joint.finish', 'north', 39, generation=1, section='n')

    # East section opened from B's left edge, using A as the thermal reference.
    s.send('joint.open', 'east', 40, source=dict(strip='road', cell='b', edge='left',
                                                  neighbors=['a']),
           sections=[dict(id='e', span=[0, 1000], reference_cell='a')], rule='J')
    s.send('joint.cut', 'east', 41, generation=1, section='e', id='e-cut',
           length=1000, width=10, depth=5)
    s.send('joint.prep', 'east', 41, generation=1, section='e', action='clean')
    s.send('joint.prep', 'east', 42, generation=1, section='e', action='dry')
    s.send('joint.seal', 'east', 43, generation=1, section='e', batch='standard',
           volume=50000, substrate_temperature=200, temperature=200)
    for start, end in ((43, 45), (45, 47), (47, 48)):
        s.send('joint.cure', 'east', end, generation=1, section='e',
               start=start, end=end, temperature=200)
    s.send('joint.finish', 'east', 48, generation=1, section='e')

    # Unsealed section on A's bottom edge, fully on the demolition side at x=600.
    s.send('joint.open', 'south', 49, source=dict(strip='road', cell='a', edge='bottom'),
           sections=[dict(id='u', span=[100, 300], reference_cell='a')], rule='J')
    return s


def assess_event(plan_id, minute=70):
    return dict(event_id=f'approve-{plan_id}', object=plan_id, minute=minute,
                generation=1,
                data=dict(strip='road', cell='a', generation=1,
                          damage=[0, 200, 400, 800], cuts=[400, 600, 1000]))


def mill_event(plan_id, cut, removals, minute=80, event_id=None, generation=1):
    return dict(event_id=event_id or f'mill-{plan_id}', object=plan_id, minute=minute,
                generation=generation,
                data=dict(plan=plan_id, cut=cut, removals=removals))


class MillingTestBase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='pave-mill-')
        self.addCleanup(directory.cleanup)
        self.s = Scenario(Path(directory.name) / 'ledger.sqlite')
        self.addCleanup(self.s.store.db.close)
        build_initial_state(self.s)


class PartialMillingTests(MillingTestBase):
    def approve(self):
        receipt = execute(self.s.store, 'milling', 'assess', assess_event('p1'))
        self.assertEqual(receipt['result'], 'accepted')
        plan = receipt['detail']
        by_cut = {line['cut']: line for line in plan['lines']}
        self.assertEqual([line['cut'] for line in plan['lines']], [400, 600, 1000])

        line400 = by_cut[400]
        self.assertTrue(line400['damage_covered'])
        self.assertFalse(line400['eligible'])
        self.assertEqual(line400['reject_reasons'], ['SECTION_SPLIT'])
        self.assertEqual([(b['joint'], b['section']) for b in line400['blocked']],
                         [('north', 'n')])
        self.assertEqual(line400['milling_area'], 400000)

        for cut in (600, 1000):
            self.assertTrue(by_cut[cut]['eligible'], by_cut[cut])
            self.assertEqual(by_cut[cut]['blocked'], [])
        self.assertEqual(by_cut[600]['milling_area'], 600000)
        self.assertEqual(by_cut[1000]['milling_area'], 1000000)

        removable_600 = {(r['joint'], r['section']): r['sealed_volume']
                         for r in by_cut[600]['removable']}
        self.assertEqual(removable_600, {('north', 'n'): 10000, ('south', 'u'): 0})
        self.assertEqual([(r['joint'], r['section']) for r in by_cut[600]['retained']],
                         [('east', 'e')])
        removable_1000 = {(r['joint'], r['section']) for r in by_cut[1000]['removable']}
        self.assertEqual(removable_1000, {('north', 'n'), ('east', 'e'), ('south', 'u')})
        self.assertEqual(by_cut[1000]['retained'], [])

        # Daily recommendation: least milling, not damage width, and the two
        # eligible lines carry different joint work lists.
        rec = plan['recommendation']
        self.assertEqual(rec['cut'], 600)
        self.assertEqual(rec['policy'], 'least-milling')
        self.assertEqual(rec['new_in_cell_edge'], 600)
        self.assertTrue(rec['deferred_work'])
        return plan

    def test_approval_lists_lines_areas_sections_and_blocker(self):
        self.approve()
        plan = query.show(self.s.store, 'milling', 'p1')
        self.assertEqual(plan['state'], 'filed')
        self.assertEqual(plan['generation'], 1)

    def test_mill_splits_material_retires_sections_and_keeps_history(self):
        self.approve()
        removals = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                    dict(joint='south', section='u', generation=1, removed_volume=0)]
        receipt = execute(self.s.store, 'milling', 'mill',
                          mill_event('p1', 600, removals))
        self.assertEqual(receipt['result'], 'accepted', receipt)
        detail = receipt['detail']
        self.assertTrue(detail['full_cell'] is False)
        self.assertEqual(fraction(detail['original_mass']), Fraction(25000))
        self.assertEqual(fraction(detail['waste_mass']), Fraction(15000))
        self.assertEqual(fraction(detail['kept_mass']), Fraction(10000))
        self.assertEqual(fraction(detail['waste_mass']) + fraction(detail['kept_mass']),
                         fraction(detail['original_mass']))
        self.assertEqual(detail['mill_rect'], [0, 0, 600, 1000])

        # Original generation is retired; repair block is a fresh generation.
        old = self.s.show('cell', 'road', 'a', 1)
        self.assertEqual(old['state'], 'milled')
        repair = self.s.show('cell', 'road', 'a', 2)
        self.assertEqual(repair['state'], 'awaiting-unload')
        self.assertEqual(repair['rect'], [0, 0, 600, 1000])
        self.assertEqual(repair['area'], 600000)

        # Retained block keeps the original handover basis and reduced material.
        retained = self.s.show('cell', 'road', 'a#retained-1', 1)
        self.assertEqual(retained['state'], 'handed-over')
        self.assertEqual(retained['rect'], [600, 0, 1000, 1000])
        self.assertEqual(fraction(retained['unload']['mass']), Fraction(10000))
        basis = retained['retained_basis']
        self.assertEqual(basis['origin_cell'], 'a')
        self.assertEqual(basis['origin_generation'], 1)
        self.assertEqual(basis['retained_rect'], [600, 0, 1000, 1000])

        # Retired sections cannot be sealed, cured or revived by a thermal reading.
        north = self.s.show('section', 'north', 'n', 1)
        self.assertEqual(north['state'], 'removed')
        self.assertEqual(north['milling_removal']['waste_volume'], 10000)
        refused = self.s.send('joint.thermal', 'north', 81, generation=1, section='n',
                              targets=[180, 220], expect=('rejected', 'SECTION_RETIRED'))
        self.assertEqual(refused['reasons'], ['SECTION_RETIRED'])
        unsealed = self.s.show('section', 'south', 'u', 1)
        self.assertEqual(unsealed['state'], 'removed')
        self.assertEqual(unsealed['milling_removal']['sealed'], False)

        # The east section stays in service and its basis points at the retained
        # block, while grid length and the seal snapshot remain the originals.
        east = self.s.show('section', 'east', 'e', 1)
        self.assertEqual(east['state'], 'complete')
        self.assertEqual(east['source']['grid_length'], 1000)
        self.assertEqual(east['source']['milling_basis']['cell'], 'a#retained-1')
        self.assertEqual(east['seal']['width'], 10)
        self.assertEqual(east['seal']['volume'], 50000)

        plan = query.show(self.s.store, 'milling', 'p1')
        self.assertEqual(plan['state'], 'consumed')
        self.assertEqual(len(plan['milling_receipt_history']), 1)

    def test_east_thermal_uses_original_reference_length(self):
        self.approve()
        removals = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                    dict(joint='south', section='u', generation=1, removed_volume=0)]
        execute(self.s.store, 'milling', 'mill', mill_event('p1', 600, removals))
        # 10 mm width, base 200, window [8,12], alpha 1/10000, strain cap 1/5,
        # original 1000 mm reference length.
        receipt = self.s.send('joint.thermal', 'east', 82, generation=1, section='e',
                              targets=[179, 221], expect=('accepted_nonconforming', 'STRAIN_EXCEEDED'))
        widths = [end['width']['display'] for end in receipt['detail']['endpoints']]
        self.assertEqual(widths, ['12.10', '7.90'])
        east = self.s.show('section', 'east', 'e', 1)
        self.assertEqual(east['state'], 'refit-required')
        self.assertEqual(len(east['finish_decision_history']), 1)
        # Thermal observation does not undo the paving handovers.
        self.assertEqual(self.s.show('cell', 'road', 'a#retained-1', 1)['state'], 'handed-over')
        self.assertEqual(self.s.show('cell', 'road', 'b', 1)['state'], 'handed-over')

    def test_new_edge_blocked_until_repair_handed_over_then_openable_from_both_sides(self):
        self.approve()
        removals = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                    dict(joint='south', section='u', generation=1, removed_volume=0)]
        execute(self.s.store, 'milling', 'mill', mill_event('p1', 600, removals))

        source_from_repair = dict(strip='road', cell='a', edge='right',
                                  neighbors=['a#retained-1'])
        self.s.send('joint.open', 'newedge', 83, source=source_from_repair,
                    sections=[dict(id='m', span=[0, 1000], reference_cell='a')], rule='J',
                    expect=('rejected', 'EDGE_NOT_HANDED_OVER'))

        # Repair block must go through the full strip pipeline; old cores cannot
        # be borrowed (it starts with no core history).
        external(self.s, 'repair-batch', at=84, mass=15000)
        self.s.send('strip.unload', 'road', 85, id='repair-unload', batch='repair-batch',
                    mass=15000, temperature=1500,
                    allocations=[dict(cell='a', generation=2, mass=15000)])
        for i, offset in enumerate((0, 5, 10)):
            self.s.send('strip.compact', 'road', 85 + offset, generation=2, cell='a',
                        id=f'rp{i}')
        self.s.send('strip.core', 'road', 105, generation=2, cell='a', id='r-core',
                    x=10, y=10, density=9600)
        self.s.send('strip.handover', 'road', 105, generation=2, cell='a')

        # Open from the repair side and verify against current rectangles.
        opened = self.s.send('joint.open', 'newedge', 106, source=source_from_repair,
                             sections=[dict(id='m', span=[0, 1000], reference_cell='a')],
                             rule='J')
        self.assertEqual(opened['result'], 'accepted')

        # The same shared edge can also be addressed from the retained side.
        source_from_kept = dict(strip='road', cell='a#retained-1', edge='left',
                                neighbors=['a'])
        opened_kept = self.s.send('joint.open', 'newedge2', 107, source=source_from_kept,
                                  sections=[dict(id='k', span=[0, 1000],
                                                 reference_cell='a#retained-1')], rule='J')
        self.assertEqual(opened_kept['result'], 'accepted')

    def test_wrong_volume_missing_section_and_contention_leave_no_half_milling(self):
        self.approve()
        good = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                dict(joint='south', section='u', generation=1, removed_volume=0)]

        bad_volume = [dict(joint='north', section='n', generation=1, removed_volume=9999),
                      dict(joint='south', section='u', generation=1, removed_volume=0)]
        r1 = execute(self.s.store, 'milling', 'mill',
                     mill_event('p1', 600, bad_volume, event_id='m-bad-volume'))
        self.assertEqual(r1['reasons'], ['REMOVAL_VOLUME_MISMATCH'])

        missing = [dict(joint='north', section='n', generation=1, removed_volume=10000)]
        r2 = execute(self.s.store, 'milling', 'mill',
                     mill_event('p1', 600, missing, event_id='m-missing'))
        self.assertEqual(r2['reasons'], ['REMOVAL_LIST_MISMATCH'])

        # Rejected attempts leave the cell and sections untouched and the plan filed.
        self.assertEqual(self.s.show('cell', 'road', 'a', 1)['state'], 'handed-over')
        self.assertEqual(self.s.show('section', 'north', 'n', 1)['state'], 'complete')
        self.assertEqual(query.show(self.s.store, 'milling', 'p1')['state'], 'filed')

        # Two executions contending for the same generation: only one can win.
        first = execute(self.s.store, 'milling', 'mill',
                        mill_event('p1', 600, good, event_id='m-first'))
        self.assertEqual(first['result'], 'accepted')
        second = execute(self.s.store, 'milling', 'mill',
                         mill_event('p1', 600, good, event_id='m-second'))
        self.assertEqual(second['result'], 'rejected')
        self.assertIn('PLAN_ALREADY_USED', second['reasons'])
        self.assertEqual(query.show(self.s.store, 'milling', 'p1')['state'], 'consumed')

    def test_rejected_list_replay_and_accepted_replay_return_original_receipts(self):
        plan = self.approve()
        good = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                dict(joint='south', section='u', generation=1, removed_volume=0)]
        bad = [dict(joint='north', section='n', generation=1, removed_volume=1)]
        rejected_event = mill_event('p1', 600, bad, event_id='m-rejected')
        first = execute(self.s.store, 'milling', 'mill', rejected_event)
        self.assertEqual(first['result'], 'rejected')
        # Resending the same rejected event returns the identical receipt.
        again = execute(self.s.store, 'milling', 'mill', dict(rejected_event))
        self.assertEqual(again, first)

        accepted_event = mill_event('p1', 600, good, event_id='m-ok')
        ok = execute(self.s.store, 'milling', 'mill', accepted_event)
        # Reopening the ledger and resending the original event returns its receipt.
        path = self.s.path
        self.s.store.db.close()
        with Store(path) as reopened:
            replayed = execute(reopened, 'milling', 'mill', dict(accepted_event))
        self.assertEqual(replayed, ok)
        self.s.store = Store(path)

    def test_plan_goes_stale_after_a_new_affected_section_opens(self):
        self.approve()
        # A new section starts on A's top edge after the approval.
        self.s.send('joint.open', 'late', 75, source=dict(strip='road', cell='a', edge='top'),
                    sections=[dict(id='late', span=[700, 800], reference_cell='a')], rule='J')
        good = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                dict(joint='south', section='u', generation=1, removed_volume=0)]
        receipt = execute(self.s.store, 'milling', 'mill',
                          mill_event('p1', 600, good, event_id='m-stale'))
        self.assertEqual(receipt['reasons'], ['PLAN_STALE'])
        self.assertEqual(self.s.show('cell', 'road', 'a', 1)['state'], 'handed-over')

    def test_storage_failure_rolls_back_the_whole_milling(self):
        self.approve()
        good = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                dict(joint='south', section='u', generation=1, removed_volume=0)]
        event = mill_event('p1', 600, good, event_id='m-crash')
        self.s.store.db.execute('''CREATE TEMP TRIGGER fail_mill BEFORE INSERT ON milling_removal
                                BEGIN SELECT RAISE(ABORT,'injected failure'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            execute(self.s.store, 'milling', 'mill', event)
        self.s.store.db.execute('DROP TRIGGER fail_mill')
        self.assertIsNone(self.s.store.receipt('m-crash'))
        self.assertEqual(self.s.show('cell', 'road', 'a', 1)['state'], 'handed-over')
        self.assertEqual(self.s.show('section', 'north', 'n', 1)['state'], 'complete')
        self.assertEqual(query.show(self.s.store, 'milling', 'p1')['state'], 'filed')
        # Once the fault clears, the original event can be committed.
        ok = execute(self.s.store, 'milling', 'mill', event)
        self.assertEqual(ok['result'], 'accepted')

    def test_tangent_touch_does_not_count_as_demolition_or_split(self):
        # A section whose east/west interval only meets the cut at one endpoint is
        # kept in place; the line stays workable.
        event = dict(event_id='approve-tangent', object='pt', minute=70, generation=1,
                     data=dict(strip='road', cell='a', generation=1,
                               damage=[0, 200, 400, 800], cuts=[300, 500]))
        plan = execute(self.s.store, 'milling', 'assess', event)['detail']
        by_cut = {line['cut']: line for line in plan['lines']}
        # At x=300 the north section [300,500) only meets the line at its west
        # endpoint.  A single-point contact keeps the whole section in place
        # rather than splitting it; the line fails only on damage coverage.
        line300 = by_cut[300]
        self.assertFalse(line300['damage_covered'])
        self.assertEqual(line300['blocked'], [])
        self.assertEqual([(r['joint'], r['section']) for r in line300['retained']],
                         [('north', 'n'), ('east', 'e')])
        # At x=500 the same section lies wholly west of the half-open boundary
        # and is demolished as a whole, still without ever being split.
        line500 = by_cut[500]
        self.assertTrue(line500['eligible'])
        self.assertEqual([(r['joint'], r['section']) for r in line500['retained']],
                         [('east', 'e')])
        self.assertEqual({(r['joint'], r['section']) for r in line500['removable']},
                         {('north', 'n'), ('south', 'u')})

    def test_changed_sealed_volume_invalidates_the_filed_list(self):
        self.approve()
        # Re-pouring a section changes its actual sealed volume: the stored
        # fingerprint no longer matches and the old removal list is rejected.
        north = self.s.store.get('joint_section', key('north', 'n', 1), ordered=False)
        north['seal']['volume'] = 10001
        self.s.store.put('joint_section', key('north', 'n', 1), north)
        good = [dict(joint='north', section='n', generation=1, removed_volume=10000),
                dict(joint='south', section='u', generation=1, removed_volume=0)]
        receipt = execute(self.s.store, 'milling', 'mill',
                          mill_event('p1', 600, good, event_id='m-repoured'))
        self.assertEqual(receipt['reasons'], ['PLAN_STALE'])


class FullCellMillingTests(MillingTestBase):
    def test_full_cell_retires_east_section_and_wastes_all_sealant(self):
        receipt = execute(self.s.store, 'milling', 'assess', assess_event('pf'))
        self.assertEqual(receipt['result'], 'accepted')
        plan = receipt['detail']
        line1000 = next(line for line in plan['lines'] if line['cut'] == 1000)
        self.assertTrue(line1000['full_cell'])
        removals = [dict(joint=r['joint'], section=r['section'], generation=r['generation'],
                         removed_volume=r['sealed_volume']) for r in line1000['removable']]
        self.assertEqual({(r['joint'], r['section']) for r in removals},
                         {('north', 'n'), ('east', 'e'), ('south', 'u')})
        sealed_total = sum(r['removed_volume'] for r in removals)
        self.assertEqual(sealed_total, 60000)

        done = execute(self.s.store, 'milling', 'mill',
                       mill_event('pf', 1000, removals, event_id='m-full'))
        self.assertEqual(done['result'], 'accepted')
        self.assertTrue(done['detail']['full_cell'])
        self.assertEqual(fraction(done['detail']['waste_mass']), Fraction(25000))
        self.assertEqual(fraction(done['detail']['kept_mass']), Fraction(0))
        self.assertIsNone(done['detail']['retained'])

        # No retained block; the repair generation covers the original rectangle.
        repair = self.s.show('cell', 'road', 'a', 2)
        self.assertEqual(repair['rect'], [0, 0, 1000, 1000])
        self.assertEqual(repair['state'], 'awaiting-unload')
        strip_view = self.s.show('strip', 'road')
        self.assertNotIn('a#retained-1', strip_view['cells'])
        # B's own paving handover stays valid.
        self.assertEqual(self.s.show('cell', 'road', 'b', 1)['state'], 'handed-over')

        # East section is retired, full original glue volume written off and a
        # later thermal observation cannot bring it back.
        east = self.s.show('section', 'east', 'e', 1)
        self.assertEqual(east['state'], 'removed')
        self.assertEqual(east['milling_removal']['waste_volume'], 50000)
        # Historical completion and actual consumption remain queryable.
        self.assertEqual(len(east['seal_event_history']), 1)
        self.assertEqual(len(east['finish_decision_history']), 1)
        refused = self.s.send('joint.thermal', 'east', 90, generation=1, section='e',
                              targets=[179, 221], expect=('rejected', 'SECTION_RETIRED'))
        self.assertEqual(refused['reasons'], ['SECTION_RETIRED'])
        self.assertEqual(self.s.show('section', 'east', 'e', 1)['state'], 'removed')
        self.assertEqual(self.s.show('sealant', 'standard')['remaining'], 40000)


if __name__ == '__main__':
    unittest.main()
