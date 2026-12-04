"""Repeatable end-to-end checks for cell-by-cell blend tickets (pave.blend).

Every scenario drives the real business entry: temporary SQLite ledger,
released pots through pave/mix handlers, strip opening with per-cell blend
recipe versions, blend ticket signing, gate acceptance/rejection, ordinary
unload continuation, ledger reopen, idempotent replay and removal of an old
generation.
"""
import io
import json
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from pave import __main__ as cli
from pave import blend, query
from pave.demo import Scenario
from pave.service import execute
from pave.store import Store, fraction

HOLE = 1
RULE_DATA = dict(density='5/2', thickness=[10, 15], cooling=10,
                 roller_temperature=[1400, 1500], initial=9000, increment=200,
                 prediction_min=9600, core_min=9600, cool_max=1300)
# 100x40 mm cells -> area 4000 mm^2; 100 g at density 5/2 gives exactly 10 mm.
CELLS = [
    dict(id='a', rect=[0, 0, 100, 40], blend_recipe='RA'),
    dict(id='b', rect=[100, 0, 200, 40], blend_recipe='RB'),
    dict(id='d', rect=[0, 40, 100, 80]),
]


class _CoeffSource:
    """Minimal Source stand-in for solver-level arithmetic checks."""

    def __init__(self, pid, passing_bp, remain):
        self.id = pid
        self.dry_coef = Fraction(4, 5)
        self.binder_coef = Fraction(1, 5)
        self.passing = {HOLE: Fraction(passing_bp)}
        self.remain = Fraction(remain)


class Ledger:
    """Small event sender over a Scenario-initialized temporary ledger."""

    def __init__(self, path):
        self.scenario = Scenario(path)
        self.store = self.scenario.store
        self.seq = 0

    def close(self):
        self.store.db.close()

    def call(self, command, obj, at, eid=None, generation=None, **data):
        self.seq += 1
        event = dict(event_id=eid or f'ev-{self.seq}', object=obj, minute=at, data=data)
        if generation is not None:
            event['generation'] = generation
        receipt = execute(self.store, command.split('.')[0], command.split('.')[1], event)
        self.scenario.receipts.append(receipt)
        return receipt, event

    def ok(self, *args, **kwargs):
        receipt, event = self.call(*args, **kwargs)
        assert receipt['result'] == 'accepted', receipt
        return receipt, event

    def reject(self, reason, *args, **kwargs):
        receipt, event = self.call(*args, **kwargs)
        assert receipt['result'] == 'rejected', receipt
        assert reason in receipt['reasons'], (reason, receipt)
        return receipt, event

    def show(self, kind, identity, sub=None, generation=None, minute=None):
        return query.show(self.store, kind, identity, sub, generation, minute)

    def reopen(self):
        self.store.db.close()
        self.store = Store(self.scenario.path)
        self.store.initialize()
        return self


def publish_world(ledger):
    """Publish gradings, bins, binder, pot recipe, cell recipes and the strip."""
    L = ledger
    L.ok('mix.publish-grading', 'GF', 0, eid='pub-gf', sieves=[HOLE], passing=[10000])
    L.ok('mix.publish-grading', 'GC', 0, eid='pub-gc', sieves=[HOLE], passing=[0])
    L.ok('mix.aggregate-bin', 'AF', 0, eid='bin-af', mass=10000, component='AGG', grading='GF')
    L.ok('mix.aggregate-bin', 'AC', 0, eid='bin-ac', mass=10000, component='AGG', grading='GC')
    L.ok('mix.binder-lot', 'D', 0, eid='bin-d', mass=10000, component='BIND')
    pot_recipe = dict(sieves=[[HOLE, [0, 10000]]], binder_ratio=['1/100', '1/1'],
                      mass_range=[1, 100000], temperature=[0, 3000],
                      heat_capacity=dict(AGG=1, BIND=1), evaporation=0)
    L.ok('mix.publish-recipe', 'PR', 0, eid='recipe-pr', **pot_recipe)
    for name, bounds in (('RA', [4000, 6000]), ('RB', [5000, 5000])):
        L.ok('mix.publish-recipe', name, 0, eid=f'recipe-{name}',
             sieves=[[HOLE, bounds]], binder_ratio=['1/4', '1/4'],
             mass_range=[1, 100000], temperature=[0, 3000],
             heat_capacity=dict(AGG=1, BIND=1), evaporation=0)
    L.ok('strip.publish-rule', 'P', 0, eid='rule-p', **RULE_DATA)
    L.ok('strip.open', 'road', 0, eid='open-road', rule='P', cells=CELLS)
    return 'RA', 'RB'


def release_pot(L, pid, at, aggregate_mass, binder_mass, grading):
    """Release a uniform pot; moisture 0 so dry aggregate == charged mass."""
    L.ok('mix.produce', pid, at, eid=f'produce-{pid}', recipe='PR')
    L.ok('mix.charge', pid, at, eid=f'charge-{pid}', id=f'charge-{pid}', lines=[
        dict(kind='aggregate_bin', source='AF' if grading == 'GF' else 'AC',
             mass=aggregate_mass, moisture=0, temperature=1500),
        dict(kind='binder_lot', source='D', mass=binder_mass, temperature=1500)])
    receipt, _ = L.ok('mix.release-batch', pid, at, eid=f'release-{pid}')
    assert receipt['reasons'] == [], receipt
    return receipt


def blend_gate(L, eid, minute, ticket='T', cell='a', generation=1,
               draws=(( 'F', 40), ('C', 60)), temperature=1500, gate_id='gate-a'):
    return L.ok('blend.unload', ticket, minute, eid=eid, generation=generation,
                id=gate_id, cell=cell, temperature=temperature,
                draws=[dict(batch=pid, mass=mass) for pid, mass in draws])


class BlendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix='blend-test-')
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'blend.sqlite'
        self.L = Ledger(self.db_path)
        self.addCleanup(self.L.close)

    # -- the canonical F=90 / C=110 whole-order coupling --------------------

    def test_tight_account_forces_one_whole_order_plan_and_blocks_bad_gate(self):
        L = self.L
        publish_world(L)
        release_pot(L, 'F', 1, 72, 18, 'GF')   # 90 g, dry:binder = 4:1, passing 100%
        release_pot(L, 'C', 1, 88, 22, 'GC')   # 110 g, dry:binder = 4:1, passing 0%
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 90)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)

        receipt, _ = L.ok('blend.ticket', 'T', 10, eid='ticket-t', strip='road',
                          cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
                          pots=['F', 'C'])
        detail = receipt['detail']
        self.assertEqual(detail['mode'], 'feasible-range')
        # Even solving A first, the only joint plan is A 40/60 and B 50/50.
        self.assertEqual(detail['plan'],
                         {'a': {'F': 40, 'C': 60}, 'b': {'F': 50, 'C': 50}})
        basis = {row['cell']: row for row in detail['basis']}
        self.assertEqual(fraction(basis['a']['mix']['sieves'][0]['passing']), 4000)
        self.assertEqual(fraction(basis['b']['mix']['sieves'][0]['passing']), 5000)
        self.assertEqual(fraction(basis['a']['mix']['binder_ratio']), Fraction(1, 4))
        self.assertEqual(fraction(basis['b']['mix']['binder_ratio']), Fraction(1, 4))
        self.assertEqual(fraction(basis['a']['thickness']), 10)
        self.assertEqual(fraction(basis['b']['thickness']), 10)
        # Signing is advice only: no debit and no reservation.
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 90)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)
        ticket = L.show('blend', 'T')
        self.assertEqual(ticket['state'], 'issued')
        self.assertEqual([c['generation'] for c in ticket['cells']], [1, 1])
        self.assertEqual(ticket['pots'], ['F', 'C'])

        # A alone is合格 at F41/C59 (41% inside [40%,60%]), but the order
        # cannot finish B afterwards: F would drop to 49 < the forced 50.
        bad, bad_event = L.reject(
            'BLEND_RESIDUAL_INFEASIBLE', 'blend.unload', 'T', 11,
            eid='gate-a-41', generation=1, id='gate-a-41', cell='a',
            temperature=1500, draws=[dict(batch='F', mass=41), dict(batch='C', mass=59)])
        self.assertEqual(bad['detail']['mix']['reasons'], [])
        self.assertEqual(fraction(bad['detail']['mix']['sieves'][0]['passing']), 4100)
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 90)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)
        self.assertEqual(L.show('cell', 'road', 'a')['state'], 'awaiting-unload')
        self.assertEqual({c['cell']: c['status'] for c in L.show('blend', 'T')['cells']},
                         {'a': 'pending', 'b': 'pending'})
        # The rejected gate event is still an immutable receipt keyed by id.
        self.assertEqual(L.show('event', 'gate-a-41')['result'], 'rejected')
        self.assertIsNotNone(bad_event)

        # The signed feasible plan can be redeemed cell by cell.
        gate_a, _ = blend_gate(L, 'ev-gate-a', 12, draws=(('F', 40), ('C', 60)),
                               gate_id='gate-a')
        self.assertEqual([d['batch'] for d in gate_a['detail']['draws']], ['F', 'C'])
        self.assertEqual([d['mass'] for d in gate_a['detail']['draws']], [40, 60])
        self.assertEqual(fraction(gate_a['detail']['batch_remaining']['F']), 50)
        self.assertEqual(fraction(gate_a['detail']['batch_remaining']['C']), 50)
        self.assertEqual(gate_a['detail']['residual']['plan'], {'b': {'F': 50, 'C': 50}})
        cell_a = L.show('cell', 'road', 'a')
        self.assertEqual(cell_a['state'], 'awaiting-handover')
        self.assertEqual(cell_a['unload']['mass'], 100)
        self.assertEqual(cell_a['unload']['temperature'], 1500)
        self.assertEqual(cell_a['unload']['minute'], 12)
        self.assertTrue(cell_a['unload']['blend'])

        # The blend unload is a real strip unload record: compaction, core and
        # handover all run through pave/compaction.py unchanged.
        for i, offset in enumerate((0, 5, 10)):
            L.ok('strip.compact', 'road', 12 + offset, generation=1, cell='a',
                 eid=f'compact-a-{i}', id=f'pass-a-{i}')
        L.ok('strip.core', 'road', 32, generation=1, cell='a', eid='core-a',
             id='core-a', x=10, y=10, density=9600)
        handed, _ = L.ok('strip.handover', 'road', 32, generation=1, cell='a',
                         eid='handover-a')
        self.assertEqual(handed['result'], 'accepted', handed)
        self.assertEqual(L.show('cell', 'road', 'a')['state'], 'handed-over')

        # B redeems the last cell exactly as witnessed by A's receipt.
        gate_b, _ = blend_gate(L, 'ev-gate-b', 33, cell='b', gate_id='gate-b',
                               draws=(('F', 50), ('C', 50)))
        self.assertEqual(gate_b['result'], 'accepted')
        self.assertEqual(L.show('blend', 'T')['state'], 'completed')
        strip_view = L.show('strip', 'road')
        receipt_ids = {row['id'] for row in strip_view['unloads']}
        self.assertIn('gate-a', receipt_ids)
        self.assertIn('gate-b', receipt_ids)
        original = L.show('event', 'ev-gate-a')
        self.assertEqual(original['detail']['ticket'], 'T')
        self.assertEqual([d['mass'] for d in original['detail']['draws']], [40, 60])

    # -- F=89 / C=110 (or F=89 / C=111): total weight is not enough -----------

    def test_ordinary_1g_theft_makes_same_application_unsignable(self):
        L = self.L
        publish_world(L)
        release_pot(L, 'F', 1, 72, 18, 'GF')    # F starts at 90, 4:1, fine
        release_pot(L, 'C', 1, 88, 22, 'GC')    # C starts at 110, 4:1, coarse
        # Another account: an ordinary single-pot unload spends 1 g of F on d.
        L.ok('strip.unload', 'road', 5, eid='ord-d-f1', id='ord-d-f1', batch='F',
             mass=1, temperature=1500,
             allocations=[dict(cell='d', generation=1, mass=1)])
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 89)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)

        rejected, _ = L.reject(
            'BLEND_INFEASIBLE', 'blend.ticket', 'T2', 10, eid='ticket-t2',
            strip='road', cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
            pots=['F', 'C'])
        self.assertEqual(rejected['result'], 'rejected')
        # No ticket entity was created and no stock moved by the refused sign.
        self.assertEqual(L.store.all('blend_ticket'), [])
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 89)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)
        self.assertEqual(L.show('cell', 'road', 'b')['state'], 'awaiting-unload')

    def test_solver_cannot_be_rescued_by_extra_coarse_grams_at_total_200(self):
        # Exact canonical coefficients for both pots (dry:binder = 4:1).
        sources = [_CoeffSource('F', 10000, 90), _CoeffSource('C', 0, 110)]
        req_a = dict(cid='a', generation=1, mass=100, holes=[(HOLE, 4000, 6000)],
                     binder=(Fraction(1, 4), Fraction(1, 4)), thickness=Fraction(10))
        req_b = dict(cid='b', generation=1, mass=100, holes=[(HOLE, 5000, 5000)],
                     binder=(Fraction(1, 4), Fraction(1, 4)), thickness=Fraction(10))
        solution = blend.solve([req_a, req_b], sources, [90, 110])
        self.assertEqual([{sources[p].id: x for p, x in c['alloc'].items()}
                          for c in solution],
                         [{'F': 40, 'C': 60}, {'F': 50, 'C': 50}])
        # F loses 1 g (ordinary unload); even giving C one extra gram keeps
        # total weight at 200 but A needs >=40 F and B needs exactly 50 F.
        self.assertIsNone(blend.solve([req_a, req_b], sources, [89, 111]))
        # The residual gate check mirrors the same coupling after A 41/59:
        # A itself passes at 41%, but only F 49 remains for B's exact 50%.
        actual_a = blend.evaluate(req_a, sources, [41, 59])
        self.assertEqual(actual_a['reasons'], [])
        self.assertIsNone(blend.solve([req_b], sources, [49, 51]))
        # While A 60/40 leaves F 50, the range certificate still covers B.
        self.assertIsNotNone(blend.solve([req_b], sources, [50, 70]))

    # -- chosen range semantics: deviating 60/40 accepted, then ordinary theft --

    def test_range_gate_accepts_deviation_then_continuation_breaks_and_reopens(self):
        L = self.L
        publish_world(L)
        release_pot(L, 'F', 1, 88, 22, 'GF')   # 110 g, 4:1, 100% passing
        release_pot(L, 'C', 1, 88, 22, 'GC')   # 110 g, 4:1, 0% passing
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 110)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 110)

        ticket, _ = L.ok('blend.ticket', 'T', 10, eid='ticket-t', strip='road',
                         cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
                         pots=['F', 'C'])
        # The solver's first suggestion is a valid 50-ish family plan; the
        # range certificate is what matters at the gate.
        self.assertTrue(ticket['detail']['plan']['a'])
        self.assertTrue(ticket['detail']['plan']['b'])

        # Scale actually prepares A as F 60 / C 40: A sits exactly at the
        # 60% boundary and the residual F 50 still certifies B's exact 50%.
        gate_a, gate_event = blend_gate(L, 'ev-gate-a60', 20,
                                        draws=(('F', 60), ('C', 40)),
                                        gate_id='gate-a60')
        self.assertEqual(gate_a['result'], 'accepted')
        self.assertEqual(fraction(gate_a['detail']['mix']['sieves'][0]['passing']), 6000)
        self.assertEqual(gate_a['detail']['mix']['reasons'], [])
        self.assertEqual(fraction(gate_a['detail']['batch_remaining']['F']), 50)
        self.assertEqual(fraction(gate_a['detail']['batch_remaining']['C']), 70)
        self.assertEqual(gate_a['detail']['residual']['plan'], {'b': {'F': 50, 'C': 50}})
        self.assertEqual(L.show('cell', 'road', 'a')['unload']['mass'], 100)

        # One effective roller pass before closing the ledger proves the
        # blend discharge is usable by compaction on the persisted record.
        L.ok('strip.compact', 'road', 23, generation=1, cell='a', eid='compact-a23',
             id='pass-a-0')
        self.assertEqual(L.show('cell', 'road', 'a')['effective_passes'], 1)

        # Reopen the ledger through a brand-new connection.
        L.reopen()

        # An ordinary (non-blend-designated) cell takes 1 g of F first.
        ordinary, _ = L.ok('strip.unload', 'road', 21, eid='ord-d-after-a',
                           id='ord-d-after-a', batch='F', mass=1, temperature=1500,
                           allocations=[dict(cell='d', generation=1, mass=1)])
        self.assertEqual(ordinary['result'], 'accepted')
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 49)
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 70)

        # Applying B with its only合格 composition (F 50 / C 50) is now impossible.
        b_refused, _ = L.reject(
            'INSUFFICIENT_BATCH', 'blend.unload', 'T', 22, eid='ev-gate-b',
            generation=1, id='gate-b', cell='b', temperature=1500,
            draws=[dict(batch='F', mass=50), dict(batch='C', mass=50)])
        self.assertIn('INSUFFICIENT_BATCH', b_refused['reasons'])
        # C balance, B's awaiting state and the ticket are untouched.
        self.assertEqual(fraction(L.show('batch', 'C')['remaining']), 70)
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 49)
        self.assertEqual(L.show('cell', 'road', 'b')['state'], 'awaiting-unload')
        self.assertEqual({c['cell']: c['status'] for c in L.show('blend', 'T')['cells']},
                         {'a': 'laid', 'b': 'pending'})
        self.assertNotIn('gate-b', {r['id'] for r in L.show('strip', 'road')['unloads']})

        # The books still show A's real 100 g, both pots' actual debits and
        # the ordinary cell's 1 g discharge.
        strip_view = L.show('strip', 'road')
        unloads = {row['id']: row for row in strip_view['unloads']}
        self.assertIn('gate-a60', unloads)
        self.assertIn('ord-d-after-a', unloads)
        self.assertEqual(unloads['gate-a60']['mass'], 100)
        batch_f = L.show('batch', 'F')
        pairs = [(fraction(m['change']), fraction(m['remaining']))
                  for m in batch_f['inventory']]
        self.assertIn((Fraction(-60), Fraction(50)), pairs)
        self.assertIn((Fraction(-1), Fraction(49)), pairs)
        self.assertEqual(L.show('cell', 'road', 'a')['unload']['mass'], 100)

        # Resending A's original submission key returns the original receipt.
        replayed = execute(L.store, 'blend', 'unload', gate_event)
        self.assertEqual(replayed, gate_a)

        # Remove the still-unhanded-over A generation through normal procedure:
        # its old 100 g becomes waste; a new generation awaits a new ticket.
        removed, _ = L.ok('strip.remove', 'road', 40, generation=1, cell='a',
                          eid='remove-a', mass=100)
        self.assertEqual(removed['result'], 'accepted')
        old_a = L.show('cell', 'road', 'a', generation=1)
        self.assertEqual(old_a['state'], 'removed')
        self.assertEqual(old_a['removal']['waste_mass'], 100)
        new_a = L.show('cell', 'road', 'a')
        self.assertEqual(new_a['generation'], 2)
        self.assertEqual(new_a['state'], 'awaiting-unload')
        self.assertEqual(new_a['blend_recipe'], 'RA')

        # The original blend receipt and ticket remain queryable with the
        # actual 60/40 grams and the residual basis used at acceptance.
        old_receipt = L.show('event', 'ev-gate-a60')
        self.assertEqual(old_receipt['result'], 'accepted')
        self.assertEqual([d['mass'] for d in old_receipt['detail']['draws']], [60, 40])
        ticket_view = L.show('blend', 'T')
        self.assertEqual(ticket_view['gate_history'][0]['id'], 'gate-a60')
        old_entry = next(c for c in ticket_view['cells'] if c['cell'] == 'a')
        self.assertEqual(old_entry['generation'], 1)
        self.assertEqual(old_entry['actual'], {'F': 60, 'C': 40})

        # The old ticket cannot open the gate for A's new generation.
        L.reject('STALE_GENERATION', 'blend.unload', 'T', 41, eid='gate-a-gen2',
                 generation=2, id='gate-a-gen2', cell='a', temperature=1500,
                 draws=[dict(batch='F', mass=50), dict(batch='C', mass=50)])
        # A fresh report against the retired generation is blocked as well.
        L.reject('CELL_ALREADY_UNLOADED', 'blend.unload', 'T', 42, eid='gate-a-oldgen',
                 generation=1, id='gate-a-oldgen', cell='a', temperature=1500,
                 draws=[dict(batch='F', mass=40), dict(batch='C', mass=60)])
        self.assertEqual(L.show('cell', 'road', 'a')['state'], 'awaiting-unload')
        self.assertEqual(L.show('cell', 'road', 'a')['generation'], 2)

        # A brand-new ticket for A generation 2 signs against the live books.
        new_ticket, _ = L.ok('blend.ticket', 'T2', 43, eid='ticket-t2', strip='road',
                             cells=[dict(cell='a', mass=100)], pots=['F', 'C'])
        self.assertEqual(new_ticket['detail']['basis'][0]['generation'], 2)
        self.assertEqual(new_ticket['detail']['plan']['a'], {'F': 40, 'C': 60})

    # -- source eligibility and no bypass around blend approval --------------

    def test_unknown_sources_and_ordinary_bypass_are_refused(self):
        L = self.L
        publish_world(L)
        release_pot(L, 'F', 1, 72, 18, 'GF')
        release_pot(L, 'C', 1, 88, 22, 'GC')
        # External supply has only proof, weight and temperature.
        L.ok('strip.external-batch', 'outside', 0, eid='external-1',
             mass=500, temperature=1540, proof='训练外供证明')
        # An in-pot batch without release decision is not a known source.
        L.ok('mix.produce', 'half', 1, eid='produce-half', recipe='PR')

        L.reject('BLEND_SOURCE_EVIDENCE_MISSING', 'blend.ticket', 'T-X', 10,
                 eid='ticket-x', strip='road',
                 cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
                 pots=['F', 'C', 'outside'])
        L.reject('BATCH_NOT_RELEASED', 'blend.ticket', 'T-H', 11,
                 eid='ticket-h', strip='road',
                 cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
                 pots=['F', 'C', 'half'])

        # A recipe-designated cell cannot be fed through ordinary single-pot
        # unload to skip blend composition approval.
        L.reject('BLEND_TICKET_REQUIRED', 'strip.unload', 'road', 12,
                 eid='bypass-a', id='bypass-a', batch='F', mass=90,
                 temperature=1500,
                 allocations=[dict(cell='a', generation=1, mass=90)])
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 90)
        # The same pots remain usable by an ordinary (undesignated) cell.
        L.ok('strip.unload', 'road', 13, eid='ordinary-d', id='ordinary-d',
             batch='F', mass=2, temperature=1500,
             allocations=[dict(cell='d', generation=1, mass=2)])
        self.assertEqual(fraction(L.show('batch', 'F')['remaining']), 88)

    # -- CLI wiring -----------------------------------------------------------

    def test_cli_registers_blend_commands_and_show_kind(self):
        db = self.db_path.parent / 'cli.sqlite'
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(['init', '--db', str(db)])
        self.assertEqual(code, 0)
        event = dict(event_id='cli-ticket', object='T', minute=10,
                     data=dict(strip='road', cells=[dict(cell='a', mass=100)],
                               pots=['F']))
        with redirect_stdout(buf):
            code = cli.main(['blend', 'ticket', '--db', str(db),
                             '--json', json.dumps(event, ensure_ascii=False)])
        self.assertEqual(code, 2)
        output = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual(output['result'], 'rejected')
        self.assertIn('MISSING_SOURCE', output['reasons'])
        # House-style aliases dispatch to the same handlers.
        alias_event = dict(event, event_id='cli-open')
        with redirect_stdout(buf):
            code = cli.main(['blend', 'open', '--db', str(db),
                             '--json', json.dumps(alias_event, ensure_ascii=False)])
        self.assertEqual(code, 2)
        self.assertIn('MISSING_SOURCE',
                      json.loads(buf.getvalue().strip().splitlines()[-1])['reasons'])
        gate_event = dict(event_id='cli-gate', object='T', minute=11,
                          generation=1, data=dict(id='g1', cell='a', temperature=1500,
                                                  draws=[dict(batch='F', mass=100)]))
        with redirect_stdout(buf):
            code = cli.main(['blend', 'gate', '--db', str(db),
                             '--json', json.dumps(gate_event, ensure_ascii=False)])
        self.assertEqual(code, 2)
        self.assertIn('MISSING_SOURCE',
                      json.loads(buf.getvalue().strip().splitlines()[-1])['reasons'])
        with redirect_stdout(buf):
            code = cli.main(['show', '--db', str(db), 'blend', 'T'])
        self.assertEqual(code, 2)
        output = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertIn('MISSING_SOURCE', output['reasons'])


if __name__ == '__main__':
    unittest.main()
