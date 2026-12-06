"""Paving geometry, actual unloads and individual cell generations."""
from . import compaction, roller
from .store import (Rejection, array, exact, fields, fraction, inside, integer,
                    interval, key, name, rational, require)

EDGES = ('left', 'right', 'bottom', 'top')
OPPOSITE = dict(left='right', right='left', bottom='top', top='bottom')


def edge(rectangle, side):
    x0, y0, x1, y1 = rectangle
    return {'left': ('x', x0, y0, y1), 'right': ('x', x1, y0, y1),
            'bottom': ('y', y0, x0, x1), 'top': ('y', y1, x0, x1)}[side]


def overlap(a, b):
    return max(a[0], b[0]) < min(a[1], b[1])


def publish(s, obj, d, g):
    fields(d, 'density thickness cooling roller_temperature initial increment prediction_min core_min cool_max')
    require(rational(d['density']) > 0 and rational(d['cooling']) > 0)
    interval(d['thickness'], lambda x: rational(x, 0))
    interval(d['roller_temperature'])
    for field in ('initial', 'prediction_min', 'core_min'):
        integer(d[field], 0, 10000)
    integer(d['increment'], 1)
    integer(d['cool_max'])
    s.put('strip_rule', obj, d, new=True)
    return obj, [], d


def open_strip(s, obj, d, g):
    fields(d, 'cells rule')
    rule = name(d['rule'])
    s.get('strip_rule', rule)
    cells = {}
    for descriptor in array(d['cells']):
        fields(descriptor, 'id rect', 'area rule')
        identity = name(descriptor['id'])
        require(identity not in cells, 'DUPLICATE_OBJECT')
        rect = array(descriptor['rect'], 4)
        x0, y0, x1, y1 = map(integer, rect)
        require(x0 < x1 and y0 < y1)
        area = (x1 - x0) * (y1 - y0)
        if 'area' in descriptor:
            require(integer(descriptor['area'], 1) == area, 'AREA_MISMATCH')
        for other in cells.values():
            a, b, c, e = other['rect']
            require(not (overlap((a, c), (x0, x1)) and overlap((b, e), (y0, y1))), 'CELL_OVERLAP')
        version = name(descriptor.get('rule', rule))
        s.get('strip_rule', version)
        cells[identity] = dict(id=identity, strip=obj, rect=rect, area=area, rule=version,
                               generation=1, state='awaiting-unload', effective_passes=0,
                               edges={side: edge(rect, side)[3] - edge(rect, side)[2] for side in EDGES})
    for identity, cell in cells.items():
        neighbors = {}
        for side in EDGES:
            axis, fixed, start, end = edge(cell['rect'], side)
            adjacent = []
            for other_id, other in cells.items():
                other_axis, other_fixed, lo, hi = edge(other['rect'], OPPOSITE[side])
                if other_id != identity and (axis, fixed) == (other_axis, other_fixed) and overlap((start, end), (lo, hi)):
                    adjacent.append(dict(cell=other_id, span=[max(start, lo), min(end, hi)]))
            neighbors[side] = adjacent
        cell['neighbors'] = neighbors
        s.put('paving_cell', key(obj, identity, 1), cell, new=True)
    strip = dict(id=obj, cells={c: 1 for c in cells}, rule=rule)
    s.put('paving_strip', obj, strip, new=True)
    return rule, [], dict(strip, geometry=list(cells.values()))


def external(s, obj, d, g):
    fields(d, 'mass temperature proof')
    mass = integer(d['mass'], 1)
    temperature = integer(d['temperature'])
    name(d['proof'])
    batch = dict(d, id=obj, state='released', remaining=exact(mass),
                 temperature=exact(temperature), origin='external')
    s.put('mix_batch', obj, batch, new=True)
    s.postings(key('mix_batch', obj), 'external', mass, mass)
    return None, [], batch


def current(s, strip, identity, generation):
    index = s.get('paving_strip', strip, ordered=False)
    require(identity in index['cells'], 'MISSING_SOURCE')
    require(generation == index['cells'][identity], 'STALE_GENERATION')
    return s.get('paving_cell', key(strip, identity, generation))


def save(s, cell):
    s.put('paving_cell', key(cell['strip'], cell['id'], cell['generation']), cell)


def unload(s, obj, d, g):
    fields(d, 'id batch mass temperature allocations')
    identity = name(d['id'])
    mass = integer(d['mass'], 1)
    start_temp = integer(d['temperature'])
    batch_id = name(d['batch'])
    batch = s.get('mix_batch', batch_id)
    require(batch['state'] == 'released', 'BATCH_NOT_RELEASED')
    remainder = fraction(batch['remaining']) - mass
    require(remainder >= 0, 'INSUFFICIENT_BATCH')
    seen = set()
    cells = []
    for allocation in array(d['allocations']):
        fields(allocation, 'cell generation mass')
        cid = name(allocation['cell'])
        require(cid not in seen, 'DUPLICATE_ALLOCATION')
        seen.add(cid)
        cell = current(s, obj, cid, integer(allocation['generation'], 1))
        require(cell['state'] == 'awaiting-unload', 'CELL_ALREADY_UNLOADED')
        cells.append((cell, integer(allocation['mass'], 1)))
    require(sum(m for _, m in cells) == mass, 'ALLOCATION_MISMATCH')
    receipt = dict(d, minute=s.minute, event_id=s.event_id, batch_temperature=batch['temperature'],
                   batch_remaining=exact(remainder))
    s.record('unload_receipt', obj, 0, identity, receipt)
    for cell, portion in cells:
        cell.update(state='awaiting-handover', unload=dict(receipt, mass=portion, total_mass=mass))
        save(s, cell)
    s.put('mix_batch', batch_id, dict(batch, remaining=exact(remainder)))
    s.postings(key('mix_batch', batch_id), 'unload', -mass, remainder, strip=obj)
    return {cell['id']: cell['rule'] for cell, _ in cells}, [], receipt


def action(s, obj, d, g, kind):
    required = {'compact': 'id', 'core': 'id x y density', 'handover': '', 'remove': 'mass'}
    optional = ('shift version start end' if kind == 'compact'
                else 'rule' if kind == 'remove' else '')
    fields(d, ('cell ' + required[kind]).strip(), optional)
    cid = name(d['cell'])
    g = integer(g, 1)
    cell = current(s, obj, cid, g)
    require(cell['state'] == 'awaiting-handover', 'CELL_NOT_WRITABLE')
    version = cell['rule']
    rule = s.get('strip_rule', version)
    owner = key(obj, cid)
    evidence = dict(event_id=s.event_id, minute=s.minute, generation=g, version=version)
    reasons = []
    if kind == 'compact':
        managed = roller.find_shift(s, obj, cid)
        schedule_fields = {'shift', 'version', 'start', 'end'} & d.keys()
        if managed is not None:
            require(schedule_fields == {'shift', 'version', 'start', 'end'}, 'SCHEDULE_FIELDS_REQUIRED')
            shift, authorisation = roller.scheduled(s, obj, cid, g, d, s.minute)
        else:
            require(not schedule_fields, 'SHIFT_NOT_FOUND')
        temp = compaction.temperature(cell, rule, s.minute)
        effective = inside(temp, rule['roller_temperature'])
        cell['effective_passes'] += int(effective)
        if not effective:
            reasons = ['ROLLER_TOO_COLD' if temp < rule['roller_temperature'][0] else 'ROLLER_TOO_HOT']
        evidence.update(id=name(d['id']), effective=effective, temperature=exact(temp), reasons=reasons,
                        predicted=min(10000, rule['initial'] + cell['effective_passes'] * rule['increment']))
        if managed is not None:
            evidence.update(shift=shift['id'], plan_version=shift['version'],
                            start=integer(d['start'], 0))
        s.record('roller_pass', owner, g, evidence['id'], evidence)
        if managed is not None:
            roller.mark_done(s, shift, authorisation)
    elif kind == 'core':
        x, y = integer(d['x']), integer(d['y'])
        x0, y0, x1, y1 = cell['rect']
        require(x0 <= x < x1 and y0 <= y < y1, 'CORE_OUTSIDE_CELL')
        require(compaction.temperature(cell, rule, s.minute) <= rule['cool_max'], 'NOT_COOL')
        density = integer(d['density'], 0, 10000)
        if density < rule['core_min']:
            reasons = ['CORE_DENSITY_LOW']
        evidence.update(id=name(d['id']), x=x, y=y, density=density, reasons=reasons)
        s.record('core_sample', owner, g, evidence['id'], evidence)
    elif kind == 'handover':
        evidence.update(compaction.decision(cell, rule, s.minute, s.history('core_sample', owner, g)))
        if evidence['reasons']:
            raise Rejection(*evidence['reasons'], detail=evidence)
        evidence.update(edges=cell['edges'], rect=cell['rect'], unload=cell['unload'],
                        grid_length=cell['rect'][2] - cell['rect'][0])
        s.record('handover', owner, g, s.event_id, evidence)
        cell.update(state='handed-over', handover=evidence)
    else:
        require(integer(d['mass'], 1) == cell['unload']['mass'], 'REMOVAL_MASS_MISMATCH')
        next_rule = name(d.get('rule', version))
        s.get('strip_rule', next_rule)
        evidence.update(waste_mass=d['mass'], unload=cell['unload'], next_generation=g + 1,
                        next_version=next_rule)
        s.record('removal_receipt', owner, g, s.event_id, evidence)
        cell.update(state='removed', removal=evidence)
        new_cell = {k: cell[k] for k in ('id', 'strip', 'rect', 'area', 'edges', 'neighbors')}
        new_cell.update(generation=g + 1, rule=next_rule, state='awaiting-unload', effective_passes=0)
        s.put('paving_cell', key(obj, cid, g + 1), new_cell, new=True)
        strip = s.get('paving_strip', obj, ordered=False)
        strip['cells'][cid] = g + 1
        s.put('paving_strip', obj, strip)
    save(s, cell)
    return version, reasons, evidence


COMMANDS = {'publish-rule': publish, 'open': open_strip, 'external-batch': external, 'unload': unload}
for operation in ('compact', 'core', 'handover', 'remove'):
    COMMANDS[operation] = lambda s, o, d, g, op=operation: action(s, o, d, g, op)
