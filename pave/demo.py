"""Synthetic, offline scenarios driven by the same command handlers as the CLI."""
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from . import query
from .service import execute
from .store import Store, fraction

SCENARIOS = ('mix-ok', 'mix-denied', 'strip-ok', 'strip-denied', 'joint-ok', 'joint-denied',
             'new-edge', 'cooling-interruption', 'thermal-refit', 'blend-ok')


class Scenario:
    def __init__(self, path):
        self.path = path
        self.store = Store(path)
        self.store.initialize()
        self.receipts = []
        self.last = None

    def send(self, command, obj, at, *, generation=None, expect=None, retry=None, **data):
        system, action = command.split('.')
        event = dict(event_id=f'e{len(self.receipts) + 1}', object=obj, minute=at, data=data)
        if generation is not None:
            event['generation'] = generation
        if retry is not None:
            event['retry_of'] = retry
        receipt = execute(self.store, system, action, event)
        if expect is None:
            assert receipt['result'] == 'accepted', receipt
        else:
            expected_status, expected_reason = expect
            assert receipt['result'] == expected_status and expected_reason in receipt['reasons'], receipt
        self.receipts.append(receipt)
        self.last = command, event, (system, action), receipt
        return receipt

    def reopen_and_replay(self):
        _, event, (system, action), receipt = self.last
        self.store.db.close()
        self.store = Store(self.path)
        assert execute(self.store, system, action, event) == receipt
        self.receipts.append(receipt)

    def show(self, kind, identity, sub=None, generation=None):
        return query.show(self.store, kind, identity, sub, generation)


def rejected(reason):
    return 'rejected', reason


def defective(reason):
    return 'accepted_nonconforming', reason


def plant(s, scale):
    for comp, rates in zip('ABC', ([2000, 5000], [5000, 8000], [8000, 9800])):
        s.send('mix.publish-grading', comp, 0, sieves=[1, 2], passing=rates)
        s.send('mix.aggregate-bin', comp, 0, mass=500 * scale, component=comp, grading=comp)
    s.send('mix.binder-lot', 'D', 0, mass=200 * scale, component='D')
    s.send('mix.publish-recipe', 'R', 0, sieves=[[1, [4300, 4500]], [2, [7000, 7200]]],
           binder_ratio=['9/100', '11/100'], mass_range=[215 * scale, 225 * scale],
           temperature=[1540, 1600], heat_capacity=dict(A=1, B=1, C=1, D=2), evaporation=240)


def batch(s, identity, at, scale, *, cold=False, wet=False):
    s.send('mix.produce', identity, at, recipe='R', plan=dict(target_mass=220 * scale))
    lines = []
    for material, mass, temp in zip('ABCD', (100, 60, 50, 20), (1600, 1500, 1400, 1694 if cold else 1700)):
        line = dict(kind='binder_lot' if material == 'D' else 'aggregate_bin', source=material,
                    mass=mass * scale, temperature=temp)
        if material != 'D':
            line['moisture'] = (2500 if wet else 1000) if material == 'A' else 0
        lines.append(line)
    s.send('mix.charge', identity, at, id='charge', lines=lines)
    expected = defective('BATCH_TEMPERATURE') if cold else defective('BATCH_MASS') if wet else None
    return s.send('mix.release-batch', identity, at, expect=expected)


def paving(s, at=0, two=False, cooling=10):
    s.send('strip.publish-rule', 'P', at, density='5/2', thickness=[10, 15], cooling=cooling,
           roller_temperature=[1400, 1500], initial=9000, increment=200,
           prediction_min=9600, core_min=9600, cool_max=1300)
    cells = [dict(id='a', rect=[0, 0, 1000, 1000])]
    if two:
        cells.append(dict(id='b', rect=[1000, 0, 2000, 1000]))
    s.send('strip.open', 'road', at, rule='P', cells=cells)


def external(s, identity, at=0, mass=25000):
    return s.send('strip.external-batch', identity, at, mass=mass, temperature=1540, proof='训练外供证明')


def unload(s, pot, at, cells='a', generation=1, mass=25000, expect=None, temperature=1500):
    return s.send('strip.unload', 'road', at, id=f'{pot}:{cells}:{generation}', batch=pot,
                  mass=mass * len(cells), temperature=temperature, expect=expect,
                  allocations=[dict(cell=cid, generation=generation, mass=mass) for cid in cells])


def pass_cell(s, cid, at, *, generation=1, bad_core=False, late=False, cooling_time=20,
              bad_thickness=False):
    for i, offset in enumerate((0, 5, 11 if late else 10)):
        s.send('strip.compact', 'road', at + offset, generation=generation, cell=cid, id=f'p{i}',
               expect=defective('ROLLER_TOO_COLD') if late and i == 2 else None)
    x = 10 if cid == 'a' else 1010
    s.send('strip.core', 'road', at + cooling_time, generation=generation, cell=cid, id='core', x=x, y=10,
           density=9599 if bad_core else 9600, expect=defective('CORE_DENSITY_LOW') if bad_core else None)
    reason = ('CORE_DENSITY_LOW' if bad_core else 'PREDICTED_DENSITY_LOW' if late else
              'THICKNESS_LOW' if bad_thickness else None)
    return s.send('strip.handover', 'road', at + cooling_time, generation=generation, cell=cid,
                  expect=rejected(reason) if reason else None)


def joint_rules(s, at=0, offsets=(-20, 20)):
    for identity, width in [('J', [8, 12]), ('W', [7, 13])]:
        s.send('joint.publish-rule', identity, at, width=width, depth=[4, 6], cleaning_life=5,
               alpha='1/10000', offsets=list(offsets), cure_temperature=[160, 220], cure_minutes=5)
    for identity, limit in [('standard', '1/5'), ('flex', '1/4')]:
        s.send('joint.publish-sealant', identity, at, temperature=[150, 250], strain=limit, life=250)
        s.send('joint.sealant-batch', identity, at, spec=identity, volume=30000)


def open_seam(s, at, *, identity='seam', source=None, sections=None, **options):
    if source is None:
        s.send('joint.substrate', 'old', at, grid_length=1000, edge_length=1000, temperature=200, proof='既有基面证明')
        source = dict(substrate='old')
    if sections is None:
        sections = [dict(id='x', span=[0, 100])]
    return s.send('joint.open', identity, at, source=source, sections=sections, rule='J', **options)


def seam(s, operation, at, cid='x', generation=1, identity='seam', **data):
    return s.send(f'joint.{operation}', identity, at, generation=generation, section=cid, **data)


def prepare(s, at, cid='x', generation=1, *, cut=True, width=10):
    if cut:
        seam(s, 'cut', at, cid, generation, id=f'cut-{at}', length=100, width=width, depth=5)
    seam(s, 'prep', at, cid, generation, action='clean')
    seam(s, 'prep', at + 1, cid, generation, action='dry')


def seal(s, at, cid='x', generation=1, *, gel='standard', volume=5000, base=200, **options):
    return seam(s, 'seal', at, cid, generation, batch=gel, volume=volume,
                substrate_temperature=base, temperature=200, **options)


def finish(s, at, cid='x', generation=1):
    for start, end, temp in ((at, at+2, 200), (at+2, at+4, 159), (at+4, at+7, 160)):
        seam(s, 'cure', end, cid, generation, start=start, end=end, temperature=temp,
             expect=defective('CURE_TEMPERATURE') if temp == 159 else None)
    seam(s, 'finish', at+7, cid, generation)
    assert s.show('section', 'seam', cid, generation)['cured'] == 5


def mixing(s, denied):
    plant(s, 1)
    receipt = batch(s, 'pot', 1, 1, cold=denied)
    evidence = receipt['detail']
    assert evidence['temperature']['numerator'] == (1539 if denied else 1540)
    assert [fraction(entry['passing']) for entry in evidence['sieves']] == [4400, 7100]
    assert fraction(evidence['mass']) == 220
    assert fraction(evidence['water']) == 10
    assert fraction(evidence['capacity']) == 240
    assert fraction(evidence['heat']) == (371760 if denied else 372000)
    if denied:
        assert s.show('binder', 'D')['remaining'] == 180
        assert s.show('batch', 'pot')['state'] == 'held'
        s.send('mix.discard', 'pot', 2)
        receipt = batch(s, 'wet-pot', 3, 1, wet=True)
        assert fraction(receipt['detail']['mass']) == 205
        assert [fraction(row['passing']) for row in receipt['detail']['sieves']] == [Fraction(850000, 185), Fraction(1345000, 185)]
        assert [row['reasons'] for row in receipt['detail']['sieves']] == [['SIEVE_HIGH'], ['SIEVE_HIGH']]
        assert s.show('batch', 'pot')['state'] == 'discarded'
    else:
        assert fraction(s.show('batch', 'pot')['remaining']) == 220
    return s.show('batch', 'pot')


def stripping(s, denied):
    paving(s, two=denied)
    external(s, 'outside', mass=50000 if denied else 25000)
    unload(s, 'outside', 10, 'ab' if denied else 'a', mass=24999 if denied else 25000)
    if denied:
        pass_cell(s, 'a', 10, late=True)
        pass_cell(s, 'b', 10, bad_thickness=True)
        assert s.show('cell', 'road', 'b')['assessment']['reasons'] == ['THICKNESS_LOW']
        s.send('strip.remove', 'road', 31, generation=1, cell='a', mass=24999)
        external(s, 'replacement', at=31)
        unload(s, 'replacement', 31, generation=2)
        pass_cell(s, 'a', 31, generation=2)
        assert s.show('cell', 'road', 'a', 1)['removal']['waste_mass'] == 24999
    else:
        pass_cell(s, 'a', 10)
    report = s.show('strip', 'road')
    assert report['handed_over'] == ['a'] and ('b' in report['unhanded']) == denied
    return report


def jointing(s, denied):
    joint_rules(s)
    open_seam(s, 0)
    prepare(s, 10)
    if denied:
        old = seal(s, 15, expect=rejected('CLEANING_EXPIRED'))
        assert s.show('sealant', 'standard')['remaining'] == 30000
        prepare(s, 16, cut=False)
        seal(s, 20, retry=old['event_id'])
    else:
        seal(s, 14, volume=4500)
    finish(s, 20)
    assert s.show('sealant', 'standard')['remaining'] == (25000 if denied else 25500)
    return s.show('joint', 'seam')


def edge_path(s, *, failure=True):
    plant(s, 250)
    paving(s, two=True)
    joint_rules(s, offsets=(-1120, -1080))
    if failure:
        batch(s, 'cold', 1, 250, cold=True)
        unload(s, 'cold', 2, expect=rejected('BATCH_NOT_RELEASED'))
        assert s.show('binder', 'D')['remaining'] == 45000
    batch(s, 'first', 2, 250)
    unload(s, 'first', 10, 'ab')
    assert fraction(s.show('batch', 'first')['remaining']) == 5000
    pass_cell(s, 'a', 10)
    outcome = pass_cell(s, 'b', 10, bad_core=failure)
    source = dict(strip='road', cell='a', edge='right', neighbors=['b'])
    sections = [dict(id='x', span=[0, 100], reference_cell='a')]
    opened = 30
    retry = None
    if failure:
        assert outcome['detail']['predicted'] == 9600
        assert outcome['detail']['core_densities'] == [9599]
        failed = open_seam(s, 30, source=source, sections=sections, expect=rejected('EDGE_NOT_HANDED_OVER'))
        assert s.show('strip', 'road')['handed_over'] == ['a']
        s.send('strip.remove', 'road', 31, generation=1, cell='b', mass=25000)
        batch(s, 'second', 31, 250)
        unload(s, 'second', 31, 'b', generation=2)
        pass_cell(s, 'b', 31, generation=2)
        assert s.show('cell', 'road', 'b', 1)['core_sample_history'][0]['density'] == 9599
        opened, retry = 51, failed['event_id']
    open_seam(s, opened, source=source, sections=sections, retry=retry)
    prepare(s, opened + 1)
    seal(s, opened + 5)
    finish(s, opened + 5)
    assert s.show('section', 'seam', 'x')['state'] == 'complete'
    return dict(strip=s.show('strip', 'road'), joint=s.show('joint', 'seam'))


def interruption(s):
    plant(s, 250)
    paving(s, two=True)
    joint_rules(s, offsets=(-1120, -1080))
    for identity, cid in [('first', 'a'), ('second', 'b')]:
        batch(s, identity, 1, 250)
        unload(s, identity, 10, cid)
    s.reopen_and_replay()
    assert fraction(s.show('batch', 'second')['remaining']) == 30000
    pass_cell(s, 'a', 10)
    open_seam(s, 30, source=dict(strip='road', cell='a', edge='left'),
              sections=[dict(id='x', span=[0, 100]), dict(id='y', span=[100, 200])])
    prepare(s, 31)
    seal(s, 35)
    finish(s, 35)
    prepare(s, 42, 'y')
    seam(s, 'prep', 44, 'y', action='wet')
    denied = seal(s, 44, 'y', expect=rejected('SUBSTRATE_WET'))
    assert s.show('sealant', 'standard')['remaining'] == 25000
    assert s.show('section', 'seam', 'x')['state'] == 'complete'
    pass_cell(s, 'b', 10, late=True)
    s.send('strip.remove', 'road', 44, generation=1, cell='b', mass=25000)
    batch(s, 'replacement', 44, 250)
    unload(s, 'replacement', 44, 'b', generation=2)
    pass_cell(s, 'b', 44, generation=2)
    prepare(s, 64, 'y', cut=False)
    seal(s, 68, 'y', retry=denied['event_id'])
    finish(s, 68, 'y')
    assert s.show('section', 'seam', 'x')['state'] == 'complete'
    return dict(strip=s.show('strip', 'road'), joint=s.show('joint', 'seam'))


def refit(s):
    plant(s, 250)
    paving(s)
    joint_rules(s, offsets=(-1120, -1080))
    batch(s, 'first', 1, 250)
    unload(s, 'first', 10)
    pass_cell(s, 'a', 10)
    open_seam(s, 30, source=dict(strip='road', cell='a', edge='left'), sections=[
        dict(id='x', span=[0, 100], rule='W'), dict(id='y', span=[100, 200]),
        dict(id='z', span=[200, 300], rule='W')])
    prepare(s, 31)
    seal(s, 35, gel='flex')
    finish(s, 35)
    prepare(s, 41, 'y')
    seal(s, 45, 'y')
    prepare(s, 46, 'z')
    for cid in 'xyz':
        receipt = seam(s, 'thermal', 48, cid, targets=[179, 221],
                       expect=defective('STRAIN_EXCEEDED') if cid == 'y' else None)
        if cid == 'y':
            assert [end['width']['display'] for end in receipt['detail']['endpoints']] == ['12.10', '7.90']
            assert all(end['strain']['display'] == '0.21' for end in receipt['detail']['endpoints'])
    denied = seal(s, 49, 'z', expect=rejected('STRAIN_EXCEEDED'))
    assert s.show('section', 'seam', 'y')['placed_volume'] == 5000
    assert s.show('section', 'seam', 'x')['state'] == 'complete'
    seam(s, 'remove', 50, 'y', volume=5000, rule='W')
    prepare(s, 50, 'y', 2)
    seal(s, 54, 'y', 2, gel='flex')
    finish(s, 54, 'y', 2)
    prepare(s, 52, 'z', width=11)
    seal(s, 56, 'z', gel='flex', volume=5500, base=199, retry=denied['event_id'])
    finish(s, 56, 'z')
    previous = s.show('section', 'seam', 'y', 1)
    assert previous['waste_volume'] == previous['placed_volume'] == 5000
    assert s.show('sealant', 'standard')['remaining'] == 25000
    assert s.show('sealant', 'flex')['remaining'] == 14500
    return dict(joint=s.show('joint', 'seam'), previous=previous)


def blend_path(s):
    """Canonical F=90/C=110 joint ticket: forced plan, cell-by-cell redemption."""
    s.send('mix.publish-grading', 'GF', 0, sieves=[1], passing=[10000])
    s.send('mix.publish-grading', 'GC', 0, sieves=[1], passing=[0])
    s.send('mix.aggregate-bin', 'AF', 0, mass=1000, component='AGG', grading='GF')
    s.send('mix.aggregate-bin', 'AC', 0, mass=1000, component='AGG', grading='GC')
    s.send('mix.binder-lot', 'D', 0, mass=1000, component='BIND')
    pot_recipe = dict(sieves=[[1, [0, 10000]]], binder_ratio=['1/100', '1/1'],
                      mass_range=[1, 100000], temperature=[0, 3000],
                      heat_capacity=dict(AGG=1, BIND=1), evaporation=0)
    s.send('mix.publish-recipe', 'PR', 0, **pot_recipe)
    for name, bounds in (('RA', [4000, 6000]), ('RB', [5000, 5000])):
        s.send('mix.publish-recipe', name, 0, sieves=[[1, bounds]],
               binder_ratio=['1/4', '1/4'], mass_range=[1, 100000], temperature=[0, 3000],
               heat_capacity=dict(AGG=1, BIND=1), evaporation=0)
    s.send('strip.publish-rule', 'P', 0, density='5/2', thickness=[10, 15], cooling=10,
           roller_temperature=[1400, 1500], initial=9000, increment=200,
           prediction_min=9600, core_min=9600, cool_max=1300)
    s.send('strip.open', 'road', 0, rule='P', cells=[
        dict(id='a', rect=[0, 0, 100, 40], blend_recipe='RA'),
        dict(id='b', rect=[100, 0, 200, 40], blend_recipe='RB'),
        dict(id='d', rect=[0, 40, 100, 80])])
    for pid, agg_mass, bind_mass, grading in (('F', 72, 18, 'GF'), ('C', 88, 22, 'GC')):
        s.send('mix.produce', pid, 1, recipe='PR')
        s.send('mix.charge', pid, 1, id=f'charge-{pid}', lines=[
            dict(kind='aggregate_bin', source='AF' if grading == 'GF' else 'AC',
                 mass=agg_mass, moisture=0, temperature=1500),
            dict(kind='binder_lot', source='D', mass=bind_mass, temperature=1500)])
        s.send('mix.release-batch', pid, 1)
    ticket = s.send('blend.ticket', 'T', 10, strip='road',
                    cells=[dict(cell='a', mass=100), dict(cell='b', mass=100)],
                    pots=['F', 'C'])
    assert ticket['detail']['plan'] == {'a': {'F': 40, 'C': 60},
                                        'b': {'F': 50, 'C': 50}}, ticket['detail']['plan']
    gate_a = s.send('blend.unload', 'T', 12, generation=1, id='gate-a', cell='a',
                    temperature=1500,
                    draws=[dict(batch='F', mass=40), dict(batch='C', mass=60)])
    assert gate_a['detail']['residual']['plan'] == {'b': {'F': 50, 'C': 50}}
    for i, offset in enumerate((0, 5, 10)):
        s.send('strip.compact', 'road', 12 + offset, generation=1, cell='a', id=f'pass-{i}')
    s.send('strip.core', 'road', 32, generation=1, cell='a', id='core-a',
           x=10, y=10, density=9600)
    s.send('strip.handover', 'road', 32, generation=1, cell='a')
    s.send('blend.unload', 'T', 33, generation=1, id='gate-b', cell='b',
           temperature=1500, draws=[dict(batch='F', mass=50), dict(batch='C', mass=50)])
    return dict(ticket=s.show('blend', 'T'), strip=s.show('strip', 'road'),
                cell_a=s.show('cell', 'road', 'a'))


def run(scenario):
    with TemporaryDirectory(prefix='pave-') as directory:
        s = Scenario(Path(directory) / 'ledger.sqlite')
        try:
            if scenario.startswith('mix-'):
                report = mixing(s, scenario.endswith('denied'))
            elif scenario.startswith('strip-'):
                report = stripping(s, scenario.endswith('denied'))
            elif scenario.startswith('joint-'):
                report = jointing(s, scenario.endswith('denied'))
            else:
                report = {'new-edge': edge_path, 'cooling-interruption': interruption,
                          'thermal-refit': refit, 'blend-ok': blend_path}[scenario](s)
            result = dict(scenario=scenario, receipts=s.receipts, report=report)
            if scenario == 'new-edge':
                normal = Scenario(Path(directory) / 'normal.sqlite')
                try:
                    result['normal'] = dict(report=edge_path(normal, failure=False), receipts=normal.receipts)
                finally:
                    normal.store.db.close()
            return result
        finally:
            s.store.db.close()
