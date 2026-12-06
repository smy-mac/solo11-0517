"""Lightweight joint refresh protocol: cursors, expiry, generation swaps,
two independent teams and the bounded-cost guarantee on a large seam.

All ledgers are temporary SQLite files and every write goes through the same
``pave.service.execute`` entry point as the CLI.  No wall clock is used.
"""
import contextlib
import io
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from pave import __main__ as pave_main
from pave import query
from pave.demo import (Scenario, defective, finish, joint_rules, open_seam,
                       prepare, rejected, seal, seam)
from pave.service import execute
from pave.store import Store


class CountingConnection:
    """Delegate to a real sqlite connection while recording every SQL text."""

    def __init__(self, real):
        self._real = real
        self.sqls = []

    def execute(self, sql, parameters=()):
        self.sqls.append(sql)
        return self._real.execute(sql, parameters)

    def executemany(self, sql, parameters):
        self.sqls.append(sql)
        return self._real.executemany(sql, parameters)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __enter__(self):
        return self._real.__enter__()

    def __exit__(self, exc_type, exc, tb):
        return self._real.__exit__(exc_type, exc, tb)

    def close(self):
        return self._real.close()


def references_table(sql, table):
    return re.search(r'(?:FROM|INTO|UPDATE|JOIN)\s+' + re.escape(table) + r'\b',
                     sql, re.IGNORECASE) is not None


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='pave-refresh-')
        self.addCleanup(self._tmp.cleanup)
        self.s = Scenario(Path(self._tmp.name) / 'ledger.sqlite')
        self.addCleanup(self._close_store)

    def _close_store(self):
        try:
            self.s.store.db.close()
        except sqlite3.Error:
            pass

    def _reopen(self):
        self.s.store.db.close()
        self.s.store = Store(self.s.path)

    def _assert_matches_show(self, merged, minute, joint='seam'):
        """Applying deltas must equal ``show joint`` light fields at (ledger, minute)."""
        full = query.show(self.s.store, 'joint', joint, minute=minute)['sections']
        for cid, record in merged.items():
            detail = full[cid]
            self.assertEqual(record['generation'], detail['generation'], cid)
            self.assertEqual(record['rule'], detail['rule'], cid)
            self.assertEqual(record['state'], detail['state'], cid)
            self.assertEqual(record['blockers'], detail.get('blockers', []), cid)

    def _setup_four_sections(self):
        """A expiry case, B already sealed, R refit/remove case, D back-fill."""
        s = self.s
        joint_rules(s)
        s.send('joint.substrate', 'old', 0, grid_length=1000, edge_length=1000,
               temperature=200, proof='既有基面证明')
        sections = [dict(id='a', span=[0, 100]),
                    dict(id='b', span=[100, 200]),
                    dict(id='r', span=[200, 300]),
                    dict(id='d', span=[300, 400])]
        s.send('joint.open', 'seam', 0, source=dict(substrate='old'), rule='J',
               sections=sections)
        # A: clean minute 10, dry minute 11 -> ready at minute 14 (life 5).
        seam(s, 'cut', 10, 'a', id='cut-a-10', length=100, width=10, depth=5)
        seam(s, 'prep', 10, 'a', action='clean')
        seam(s, 'prep', 11, 'a', action='dry')
        # B: same old cleaning deadline, but sealed at minute 13.
        seam(s, 'cut', 10, 'b', id='cut-b-10', length=100, width=10, depth=5)
        seam(s, 'prep', 10, 'b', action='clean')
        seam(s, 'prep', 11, 'b', action='dry')
        seal(s, 13, 'b')
        # R: ready at 14 and sealed with the standard (strain 1/5) sealant.
        seam(s, 'cut', 10, 'r', id='cut-r-10', length=100, width=10, depth=5)
        seam(s, 'prep', 10, 'r', action='clean')
        seam(s, 'prep', 11, 'r', action='dry')
        seal(s, 14, 'r')

    def test_one_credential_covers_expiry_backfill_recovery_and_refit(self):
        s = self.s
        self._setup_four_sections()

        first = query.refresh(s.store, 'seam', 14)
        self.assertTrue(first['baseline'])
        self.assertEqual(first['total'], 4)
        credential = first['credential']
        self.assertTrue(credential)
        merged = dict(first['sections'])
        self.assertEqual(set(merged), {'a', 'b', 'r', 'd'})
        self.assertEqual(merged['a'], {'id': 'a', 'generation': 1, 'rule': 'J',
                                       'state': 'ready', 'blockers': []})
        self.assertEqual(merged['b']['state'], 'curing')
        self.assertEqual(merged['r']['state'], 'curing')
        self.assertEqual(merged['d']['blockers'], ['NO_CUT'])
        self._assert_matches_show(merged, 14)

        # Legal work for another section carrying an EARLIER minute (D cut at 5),
        # submitted after the first list: sequence position must still surface it.
        seam(s, 'cut', 5, 'd', id='cut-d-5', length=100, width=10, depth=5)

        # Credential must survive exiting and reopening the ledger.
        self._reopen()

        expired = query.refresh(s.store, 'seam', 15, credential=credential)
        self.assertFalse(expired['baseline'])
        self.assertEqual(set(expired['changed']), {'a', 'd'})
        self.assertEqual(expired['sections']['a'],
                         {'id': 'a', 'generation': 1, 'rule': 'J', 'state': 'cut',
                          'blockers': ['CLEANING_EXPIRED']})
        self.assertEqual(expired['sections']['d']['state'], 'cut')
        self.assertEqual(expired['sections']['d']['blockers'], ['CLEANING_MISSING'])
        self.assertNotIn('b', expired['sections'])  # sealed neighbor unaffected
        self.assertNotIn('r', expired['sections'])
        self.assertGreaterEqual(expired['as_of_seq'], first['as_of_seq'])
        merged.update(expired['sections'])
        self._assert_matches_show(merged, 15)

        # Normal entry re-cleans and re-dries A at the same evaluation minute 15.
        seam(s, 'prep', 15, 'a', action='clean')
        seam(s, 'prep', 15, 'a', action='dry')
        recovered = query.refresh(s.store, 'seam', 15, credential=credential)
        self.assertEqual(recovered['changed'], ['a'])
        self.assertEqual(recovered['sections']['a']['state'], 'ready')
        self.assertEqual(recovered['sections']['a']['blockers'], [])
        merged.update(recovered['sections'])
        self._assert_matches_show(merged, 15)

        # Repeating the identical refresh delivers nothing new.
        repeat = query.refresh(s.store, 'seam', 15, credential=credential)
        self.assertEqual(repeat['changed'], [])
        self.assertEqual(repeat['sections'], {})
        self._assert_matches_show(merged, 15)

        # R runs through cure, completion and a thermal-driven refit.
        finish(s, 14, 'r')
        seam(s, 'thermal', 22, 'r', targets=[179, 221],
             expect=defective('STRAIN_EXCEEDED'))
        seam(s, 'thermal', 23, 'r', targets=[180, 220])
        refit = query.refresh(s.store, 'seam', 23, credential=credential)
        self.assertEqual(set(refit['changed']), {'a', 'r'})
        self.assertEqual(refit['sections']['r']['state'], 'refit-required')
        self.assertEqual(refit['sections']['r']['blockers'], [])
        # A's fresh cleaning life (clean at 15, life 5) also expired by minute 23.
        self.assertEqual(refit['sections']['a']['state'], 'cut')
        self.assertIn('CLEANING_EXPIRED', refit['sections']['a']['blockers'])
        merged.update(refit['sections'])
        self._assert_matches_show(merged, 23)

        # Actual refit removal: only the new generation replaces R's record.
        seam(s, 'remove', 24, 'r', volume=5000, rule='W')
        swapped = query.refresh(s.store, 'seam', 24, credential=credential)
        self.assertEqual(swapped['changed'], ['r'])
        self.assertEqual(swapped['sections']['r'],
                         {'id': 'r', 'generation': 2, 'rule': 'W',
                          'state': 'awaiting-cut', 'blockers': ['NO_CUT']})
        merged.update(swapped['sections'])
        self._assert_matches_show(merged, 24)

        # The full audit query still reaches old-generation seal and removal proof.
        old_gen = query.show(s.store, 'section', 'seam', 'r', generation=1)
        self.assertEqual(old_gen['state'], 'removed')
        self.assertEqual(len(old_gen['seal_event_history']), 1)
        self.assertEqual(len(old_gen['removal_receipt_history']), 1)
        self.assertEqual(old_gen['removal']['next_generation'], 2)
        self.assertEqual(old_gen['removal']['waste_volume'], 5000)
        self.assertEqual(old_gen['placed_volume'], 5000)
        new_gen = query.show(s.store, 'section', 'seam', 'r', generation=2, minute=24)
        self.assertEqual((new_gen['generation'], new_gen['rule'], new_gen['state']),
                         (2, 'W', 'awaiting-cut'))
        self.assertEqual(new_gen['blockers'], ['NO_CUT'])

    def test_same_minute_recovery_two_teams_different_starts(self):
        s = self.s
        joint_rules(s)
        open_seam(s, 0, sections=[dict(id='w', span=[0, 100])])
        # W is ready at minute 12: clean at 8 (life 5 -> deadline 13), dry at 9.
        seam(s, 'cut', 8, 'w', id='cut-w-8', length=100, width=10, depth=5)
        seam(s, 'prep', 8, 'w', action='clean')
        seam(s, 'prep', 9, 'w', action='dry')

        team_a = query.refresh(s.store, 'seam', 12)
        cred_a = team_a['credential']
        merged_a = dict(team_a['sections'])
        team_b = query.refresh(s.store, 'seam', 12)  # second team, same ready point
        cred_b = team_b['credential']
        merged_b = dict(team_b['sections'])
        self.assertNotEqual(cred_a, cred_b)
        self.assertEqual(merged_a['w']['state'], 'ready')

        # Both credentials survive a program restart / ledger reopen.
        self._reopen()

        # Offline burst at the same minute 12: wet is recorded first, and team B
        # takes its list while the substrate is wet (its credential stops here).
        seam(s, 'prep', 12, 'w', action='wet')
        wet_b = query.refresh(s.store, 'seam', 12, credential=cred_b)
        self.assertEqual(wet_b['changed'], ['w'])
        self.assertEqual(wet_b['sections']['w']['state'], 'cut')
        self.assertEqual(wet_b['sections']['w']['blockers'], ['SUBSTRATE_WET'])
        merged_b.update(wet_b['sections'])
        self._assert_matches_show(merged_b, 12)

        # Recovery pair, same minute, ordered by submission sequence.
        seam(s, 'prep', 12, 'w', action='clean')
        seam(s, 'prep', 12, 'w', action='dry')

        # Team A started from the ready record: converged latest projection is the
        # same four-field record, so no replacement is needed for its list.
        back_a = query.refresh(s.store, 'seam', 12, credential=cred_a)
        self.assertEqual(back_a['changed'], [])
        self.assertEqual(back_a['sections'], {})
        self._assert_matches_show(merged_a, 12)

        # The team holding the wet credential must still receive recovery ready.
        back_b = query.refresh(s.store, 'seam', 12, credential=cred_b)
        self.assertEqual(back_b['changed'], ['w'])
        self.assertEqual(back_b['sections']['w']['state'], 'ready')
        self.assertEqual(back_b['sections']['w']['blockers'], [])
        self.assertEqual(back_b['as_of_seq'], back_a['as_of_seq'])
        merged_b.update(back_b['sections'])
        self._assert_matches_show(merged_b, 12)

        # Cursors are caught up; repeats stay empty for both teams.
        self.assertEqual(query.refresh(s.store, 'seam', 12, credential=cred_a)['changed'], [])
        self.assertEqual(query.refresh(s.store, 'seam', 12, credential=cred_b)['changed'], [])

        # A later real write reaches each independent cursor from its own start.
        seal(s, 12, 'w')
        for credential, merged in ((cred_a, merged_a), (cred_b, merged_b)):
            later = query.refresh(s.store, 'seam', 12, credential=credential)
            self.assertEqual(later['changed'], ['w'])
            self.assertEqual(later['sections']['w']['state'], 'curing')
            self.assertEqual(later['sections']['w']['blockers'], [])
            merged.update(later['sections'])
            self._assert_matches_show(merged, 12)

    def test_intermediate_ledger_frames_can_be_delivered_in_sequence(self):
        s = self.s
        joint_rules(s)
        open_seam(s, 0, sections=[dict(id='w', span=[0, 100])])
        seam(s, 'cut', 8, 'w', id='cut-w-8', length=100, width=10, depth=5)
        seam(s, 'prep', 8, 'w', action='clean')
        seam(s, 'prep', 9, 'w', action='dry')

        first = query.refresh(s.store, 'seam', 12)
        credential = first['credential']
        merged = dict(first['sections'])
        self.assertEqual(merged['w']['state'], 'ready')

        seam(s, 'prep', 12, 'w', action='wet')
        wet = query.refresh(s.store, 'seam', 12, credential=credential)
        self.assertEqual(wet['sections']['w']['blockers'], ['SUBSTRATE_WET'])
        merged.update(wet['sections'])
        self._assert_matches_show(merged, 12)
        self.assertEqual(wet['minute'], 12)
        self.assertIsInstance(wet['as_of_seq'], int)

        seam(s, 'prep', 12, 'w', action='clean')
        reclean = query.refresh(s.store, 'seam', 12, credential=credential)
        self.assertEqual(reclean['sections']['w']['blockers'], ['DRYING_MISSING'])
        merged.update(reclean['sections'])
        self._assert_matches_show(merged, 12)

        seam(s, 'prep', 12, 'w', action='dry')
        recovered = query.refresh(s.store, 'seam', 12, credential=credential)
        self.assertEqual(recovered['changed'], ['w'])
        self.assertEqual(recovered['sections']['w']['state'], 'ready')
        merged.update(recovered['sections'])
        self._assert_matches_show(merged, 12)

        # An older response's credential chain keeps catching up afterwards.
        seam(s, 'prep', 13, 'w', action='wet')
        again_wet = query.refresh(s.store, 'seam', 13, credential=credential)
        self.assertEqual(again_wet['sections']['w']['blockers'], ['SUBSTRATE_WET'])
        merged.update(again_wet['sections'])
        self._assert_matches_show(merged, 13)

    def test_retransmit_rejection_and_rollback_do_not_change_state(self):
        s = self.s
        joint_rules(s)
        open_seam(s, 0)
        prepare(s, 10)  # cut/clean at 10, dry at 11 -> ready at 14

        first = query.refresh(s.store, 'seam', 14)
        credential = first['credential']
        self.assertEqual(first['sections']['x']['state'], 'ready')

        # Identical retransmission of the last submitted event returns the same
        # receipt and consumes no new sequence position.
        _command, event, (system, action), receipt = s.last
        event_count = s.store.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        self.assertEqual(execute(s.store, system, action, event), receipt)
        self.assertEqual(s.store.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],
                         event_count)
        self.assertEqual(query.refresh(s.store, 'seam', 14, credential=credential)['changed'], [])

        # A business rejection keeps its receipt but rolls back every snapshot write.
        seal(s, 14, expect=rejected('INSUFFICIENT_SEALANT'), volume=99999)
        self.assertEqual(query.refresh(s.store, 'seam', 14, credential=credential)['changed'], [])
        self.assertEqual(query.show(s.store, 'section', 'seam', 'x', minute=14)['state'], 'ready')

        # A storage failure injected on the section update rolls the whole event back.
        s.store.db.execute('''CREATE TEMP TRIGGER fail_refresh_rollback
                              BEFORE UPDATE ON joint_section
                              BEGIN SELECT RAISE(ABORT, 'injected refresh rollback'); END''')
        rolled_back = dict(event_id='rollback-prep-1', object='seam', minute=14,
                           type='joint.prep', generation=1,
                           data=dict(section='x', action='clean'))
        with self.assertRaises(sqlite3.Error):
            execute(s.store, 'joint', 'prep', rolled_back)
        self.assertIsNone(s.store.receipt('rollback-prep-1'))
        s.store.db.execute('DROP TRIGGER fail_refresh_rollback')
        self.assertEqual(query.refresh(s.store, 'seam', 14, credential=credential)['changed'], [])

        # The original key may be re-sent after the rollback and then becomes visible.
        retry_receipt = execute(s.store, 'joint', 'prep', rolled_back)
        self.assertEqual(retry_receipt['result'], 'accepted')
        after = query.refresh(s.store, 'seam', 14, credential=credential)
        self.assertEqual(after['changed'], ['x'])
        # Re-clean replaces the preparation and wipes the prior dry evidence, so
        # the projected blockers honestly report DRYING_MISSING.
        self.assertEqual(after['sections']['x']['blockers'], ['DRYING_MISSING'])
        seam(s, 'prep', 14, 'x', action='dry')
        redry = query.refresh(s.store, 'seam', 14, credential=credential)
        self.assertEqual(redry['sections']['x']['state'], 'ready')
        self._assert_matches_show(dict(first['sections'], **redry['sections']), 14)

    def test_evaluation_minute_can_move_backward(self):
        s = self.s
        joint_rules(s)
        open_seam(s, 0)
        prepare(s, 10)  # clean@10 -> deadline 15, dry@11

        first = query.refresh(s.store, 'seam', 14)
        credential = first['credential']
        merged = dict(first['sections'])
        self.assertEqual(merged['x']['state'], 'ready')

        expired = query.refresh(s.store, 'seam', 15, credential=credential)
        self.assertEqual(expired['sections']['x']['state'], 'cut')
        self.assertEqual(expired['sections']['x']['blockers'], ['CLEANING_EXPIRED'])
        merged.update(expired['sections'])
        self._assert_matches_show(merged, 15)

        # A later poll at the earlier minute 14 must re-deliver ready instead of
        # leaving the merged list stuck at the expired projection.
        back = query.refresh(s.store, 'seam', 14, credential=credential)
        self.assertEqual(back['changed'], ['x'])
        self.assertEqual(back['sections']['x']['state'], 'ready')
        self.assertEqual(back['sections']['x']['blockers'], [])
        merged.update(back['sections'])
        self._assert_matches_show(merged, 14)

    def test_unknown_credential_and_missing_joint(self):
        joint_rules(self.s)
        open_seam(self.s, 0)
        with self.assertRaises(Exception) as caught:
            query.refresh(self.s.store, 'seam', 14, credential='does-not-exist')
        self.assertEqual(list(caught.exception.codes), ['CREDENTIAL_NOT_FOUND'])
        with self.assertRaises(Exception) as caught2:
            query.refresh(self.s.store, None, 14)
        self.assertEqual(list(caught2.exception.codes), ['MISSING_SOURCE'])

    def test_large_seam_small_refresh_does_not_traverse_quiet_sections(self):
        s = self.s
        joint_rules(s)
        s.send('joint.substrate', 'old', 0, grid_length=1000, edge_length=100000,
               temperature=200, proof='既有基面证明')
        quiet = [dict(id=f'q{i:03d}', span=[100 + i * 100, 200 + i * 100])
                 for i in range(200)]
        sections = [dict(id='a', span=[0, 100])] + quiet
        s.send('joint.open', 'seam', 0, source=dict(substrate='old'), rule='J',
               sections=sections)
        seam(s, 'cut', 10, 'a', id='cut-a-10', length=100, width=10, depth=5)
        seam(s, 'prep', 10, 'a', action='clean')
        seam(s, 'prep', 11, 'a', action='dry')
        # A batch of historical business rejections attached to other sections.
        for i in range(30):
            seal(s, 12, f'q{i:03d}', expect=rejected('NO_CUT'))

        first = query.refresh(s.store, 'seam', 14)
        credential = first['credential']
        self.assertEqual(first['total'], 201)
        self.assertEqual(len(first['sections']), 201)
        self.assertEqual(first['sections']['a']['state'], 'ready')
        # First list is allowed to read the whole seam and agrees with full show.
        full14 = query.show(s.store, 'joint', 'seam', minute=14)['sections']
        for cid in ('a', 'q000', 'q199'):
            self.assertEqual(first['sections'][cid]['state'], full14[cid]['state'])
            self.assertEqual(first['sections'][cid]['blockers'],
                             full14[cid].get('blockers', []))

        counter = CountingConnection(s.store.db)
        s.store.db = counter
        evaluated = []
        original_light = query.light_section

        def counting_light(store, jid, sid, minute, rules_cache=None):
            record = original_light(store, jid, sid, minute, rules_cache)
            evaluated.append(json.loads(sid)[1])
            return record

        query.light_section = counting_light
        evidence_tables = ('cut_receipt', 'preparation_event', 'seal_event',
                           'cure_interval', 'thermal_observation', 'removal_receipt',
                           'finish_decision', 'removal_receipt')
        try:
            # Small refresh 1: A's cleaning deadline (15) arrives with no writes.
            counter.sqls.clear()
            evaluated.clear()
            expiry = query.refresh(s.store, 'seam', 15, credential=credential)
            self.assertEqual(expiry['changed'], ['a'])
            self.assertEqual(expiry['sections']['a']['blockers'], ['CLEANING_EXPIRED'])
            self.assertEqual(evaluated, ['a'])
            self.assertFalse(any(cid.startswith('q') for cid in evaluated))
            self.assertFalse(any(references_table(sql, t) for sql in counter.sqls
                                 for t in evidence_tables))
            self.assertFalse(any(references_table(sql, 'joint') for sql in counter.sqls))
            full15 = query.show(s.store, 'joint', 'seam', minute=15)['sections']
            self.assertEqual(expiry['sections']['a']['state'], full15['a']['state'])
            self.assertEqual(expiry['sections']['a']['blockers'], full15['a']['blockers'])

            # Repeat the same expiry refresh: only the due A is re-checked.
            counter.sqls.clear()
            evaluated.clear()
            repeat_expiry = query.refresh(s.store, 'seam', 15, credential=credential)
            self.assertEqual(repeat_expiry['changed'], [])
            self.assertEqual(evaluated, ['a'])
            self.assertFalse(any(cid.startswith('q') for cid in evaluated))

            # Real recovery through the normal entry, still at minute 15.
            seam(s, 'prep', 15, 'a', action='clean')
            seam(s, 'prep', 15, 'a', action='dry')
            counter.sqls.clear()
            evaluated.clear()
            recovery = query.refresh(s.store, 'seam', 15, credential=credential)
            self.assertEqual(recovery['changed'], ['a'])
            self.assertEqual(recovery['sections']['a']['state'], 'ready')
            self.assertEqual(evaluated, ['a'])
            self.assertFalse(any(cid.startswith('q') for cid in evaluated))
            self.assertFalse(any(references_table(sql, t) for sql in counter.sqls
                                 for t in evidence_tables))

            # Repeat the identical recovery refresh: zero section evaluations and
            # a small, fixed number of SQL statements -- no 200-section traversal.
            counter.sqls.clear()
            evaluated.clear()
            quiet_repeat = query.refresh(s.store, 'seam', 15, credential=credential)
            self.assertEqual(quiet_repeat['changed'], [])
            self.assertEqual(evaluated, [])
            self.assertLessEqual(len(counter.sqls), 16)
            self.assertFalse(any(references_table(sql, t) for sql in counter.sqls
                                 for t in evidence_tables))
            self.assertFalse(any(references_table(sql, 'joint') for sql in counter.sqls))

            # The count is repeatable: a second identical call stays cheap.
            counter.sqls.clear()
            evaluated.clear()
            quiet_repeat_2 = query.refresh(s.store, 'seam', 15, credential=credential)
            self.assertEqual(quiet_repeat_2['changed'], [])
            self.assertEqual(evaluated, [])
            self.assertLessEqual(len(counter.sqls), 16)
        finally:
            query.light_section = original_light

        # The quiet sections remain exactly as the full query projects them.
        full_final = query.show(s.store, 'joint', 'seam', minute=15)['sections']
        for cid in ('q000', 'q050', 'q199'):
            self.assertEqual(full_final[cid]['state'], 'awaiting-cut')
            self.assertEqual(full_final[cid]['blockers'], ['NO_CUT'])

    def test_cli_refresh_entry_first_list_and_credential_refresh(self):
        with tempfile.TemporaryDirectory(prefix='pave-cli-') as directory:
            path = Path(directory) / 'cli.sqlite'
            scenario = Scenario(path)
            joint_rules(scenario)
            open_seam(scenario, 0)
            prepare(scenario, 10)
            scenario.store.db.close()

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = pave_main.main(['refresh', '--db', str(path), '--joint', 'seam',
                                       '--minute', '14'])
            self.assertEqual(code, 0)
            first = json.loads(buffer.getvalue())
            self.assertEqual(first['result'], 'accepted')
            detail = first['detail']
            self.assertTrue(detail['baseline'])
            self.assertEqual(detail['sections']['x']['state'], 'ready')
            credential = detail['credential']

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = pave_main.main(['refresh', '--db', str(path), '--credential',
                                       credential, '--minute', '15'])
            self.assertEqual(code, 0)
            second = json.loads(buffer.getvalue())['detail']
            self.assertEqual(second['changed'], ['x'])
            self.assertEqual(second['sections']['x']['state'], 'cut')
            self.assertEqual(second['sections']['x']['blockers'], ['CLEANING_EXPIRED'])

            # The original full query entry still works over the same ledger.
            audit = Store(path)
            try:
                full = query.show(audit, 'joint', 'seam', minute=15)
                self.assertEqual(full['sections']['x']['blockers'], ['CLEANING_EXPIRED'])
            finally:
                audit.db.close()


if __name__ == '__main__':
    unittest.main()
