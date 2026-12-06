"""Independent section work, sealant debits, thermal refits and cure."""
from . import curing, isolation, strip
from .store import (Rejection, array, exact, fields, fraction, inside, integer, interval,
                    key, name, rational, require)


def rule(s, obj, d, g):
    fields(d, 'width depth cleaning_life alpha offsets cure_temperature cure_minutes')
    for field in ('width', 'depth'):
        interval(d[field], lambda x: integer(x, 1))
    interval(d['offsets'])
    interval(d['cure_temperature'])
    integer(d['cleaning_life'], 1)
    integer(d['cure_minutes'], 1)
    rational(d['alpha'], 0)
    s.put('joint_rule', obj, d, new=True)
    return obj, [], d


def sealant_spec(s, obj, d, g):
    fields(d, 'temperature strain life')
    interval(d['temperature'])
    rational(d['strain'], 0)
    integer(d['life'], 1)
    s.put('sealant_spec', obj, d, new=True)
    return obj, [], d


def sealant_batch(s, obj, d, g):
    fields(d, 'spec volume', 'made_at')
    version = name(d['spec'])
    spec = s.get('sealant_spec', version)
    remaining = integer(d['volume'], 0)
    made = integer(d.get('made_at', s.minute), 0, s.minute)
    batch = dict(d, id=obj, remaining=remaining, made_at=made, expires=made + spec['life'])
    s.put('sealant_batch', obj, batch, new=True)
    s.postings(key('sealant_batch', obj), 'initial', remaining, remaining)
    return version, [], batch


def substrate(s, obj, d, g):
    fields(d, 'grid_length edge_length temperature proof')
    integer(d['grid_length'], 1)
    integer(d['edge_length'], 1)
    integer(d['temperature'])
    name(d['proof'])
    s.put('substrate', obj, d, new=True)
    return None, [], d


def new_edge(s, src, span, anchor):
    fields(src, 'strip cell edge', 'neighbors')
    strip_id, cid = name(src['strip']), name(src['cell'])
    side = src['edge']
    require(side in strip.EDGES)
    listing = s.get('paving_strip', strip_id, ordered=False)['cells']
    require(cid in listing, 'MISSING_SOURCE')
    primary = strip.current(s, strip_id, cid, listing[cid])
    _, _, offset, end = strip.edge(primary['rect'], side)
    require(span[1] <= end - offset, 'SECTION_OUTSIDE_EDGE')
    physical = [offset + x for x in span]
    adjacent = [n for n in primary['neighbors'][side] if strip.overlap(n['span'], physical)]
    require(len(adjacent) <= 1, 'EDGE_SPANS_MULTIPLE_NEIGHBORS')
    if adjacent:
        neighbor = adjacent[0]
        require(neighbor['span'][0] <= physical[0] and physical[1] <= neighbor['span'][1],
                'EDGE_SPANS_BOUNDARY')
    expected = {n['cell'] for n in adjacent}
    refs = src.get('neighbors', [])
    require(type(refs) is list)
    names = [name(ref) for ref in refs]
    require(len(names) == len(expected) and set(names) == expected, 'EDGE_REFERENCES_INCOMPLETE')
    require(anchor in expected | {cid} if expected else anchor in (None, cid), 'INVALID_REFERENCE_CELL')
    handovers = {}
    for identity in [cid, *names]:
        cell = strip.current(s, strip_id, identity, listing[identity])
        require(cell['state'] == 'handed-over', 'EDGE_NOT_HANDED_OVER')
        handovers[identity] = cell['handover']
    ref = handovers[anchor or cid]
    ref_side = side if (anchor or cid) == cid else strip.OPPOSITE[side]
    return dict(grid_length=ref['grid_length'], edge_length=ref['edges'][ref_side],
                temperature=ref['temperature'], handovers=handovers, reference_cell=anchor or cid)


def open_joint(s, obj, d, g):
    fields(d, 'source rule sections')
    source_data = d['source']
    require(type(source_data) is dict)
    existing = 'substrate' in source_data
    base = None
    if existing:
        fields(source_data, 'substrate')
        base = s.get('substrate', name(source_data['substrate']))
    default = name(d['rule'])
    s.get('joint_rule', default)
    generations = {}
    spans = []
    for item in array(d['sections']):
        fields(item, 'id span', 'rule reference_cell neighbors')
        identity = name(item['id'])
        require(identity not in generations, 'DUPLICATE_OBJECT')
        start, end = interval(item['span'], lambda x: integer(x, 0))
        require(start < end and all(not strip.overlap((start, end), other) for other in spans), 'SECTION_OVERLAP')
        spans.append((start, end))
        version = name(item.get('rule', default))
        rules = s.get('joint_rule', version)
        if existing:
            require('reference_cell' not in item and 'neighbors' not in item)
            require(end <= base['edge_length'], 'SECTION_OUTSIDE_EDGE')
            proof = base
        else:
            anchor = name(item['reference_cell']) if 'reference_cell' in item else None
            edge_source = dict(source_data, neighbors=item['neighbors']) if 'neighbors' in item else source_data
            proof = new_edge(s, edge_source, (start, end), anchor)
            proof['edge_source'] = edge_source
        temp = proof['temperature'] if existing else fraction(proof['temperature'])
        targets = [exact(temp + x) for x in rules['offsets']]
        section = dict(id=identity, joint=obj, span=item['span'], length=end-start,
                       source=proof, rule=version, targets=targets, generation=1,
                       state='awaiting-cut', cured=0)
        s.put('joint_section', key(obj, identity, 1), section, new=True)
        generations[identity] = 1
    joint = dict(id=obj, source=source_data, sections=generations, rule=default)
    s.put('joint', obj, joint, new=True)
    return default, [], joint


def prep_reasons(section, rule, minute):
    if 'cut' not in section:
        return ['NO_CUT']
    reasons = list(section['cut']['reasons'])
    prep = section.get('preparation', {})
    if prep.get('wet'):
        reasons.append('SUBSTRATE_WET')
    elif 'clean' not in prep:
        reasons.append('CLEANING_MISSING')
    else:
        if minute >= prep['clean']['minute'] + rule['cleaning_life']:
            reasons.append('CLEANING_EXPIRED')
        if 'dry' not in prep:
            reasons.append('DRYING_MISSING')
    return reasons


def adaptation(section, rules, sealed):
    return curing.adaptation(sealed['width'], sealed['substrate_temperature'],
                             list(map(fraction, section['targets'])),
                             section['source']['grid_length'], rules, sealed['strain'])


def action(s, obj, d, g, kind):
    required = {'cut': 'id length width depth', 'prep': 'action', 'seal': 'batch volume substrate_temperature temperature',
                'thermal': 'targets', 'cure': 'start end temperature', 'finish': '', 'remove': 'volume'}
    fields(d, ('section ' + required[kind]).strip(), 'rule' if kind == 'remove' else '')
    cid, g = name(d['section']), integer(g, 1)
    joint = s.get('joint', obj, ordered=False)
    require(cid in joint['sections'], 'MISSING_SOURCE')
    require(joint['sections'][cid] == g, 'STALE_GENERATION')
    identity, owner = key(obj, cid, g), key(obj, cid)
    section = s.get('joint_section', identity)
    version = section['rule']
    rules = s.get('joint_rule', version)
    state = section['state']
    sealed = section.get('seal')
    evidence = dict(event_id=s.event_id, minute=s.minute, generation=g, version=version)
    reasons = []
    receipt_id = s.event_id
    if kind == 'cut':
        require(not sealed, 'ALREADY_SEALED')
        require(integer(d['length'], 1) == section['length'], 'CUT_LENGTH_MISMATCH')
        for dim in ('width', 'depth'):
            measurement = integer(d[dim], 1)
            lo, hi = rules[dim]
            if not lo <= measurement <= hi:
                reasons.append(f'{dim.upper()}_TOO_' + ('LOW' if measurement < lo else 'HIGH'))
        receipt_id = name(d['id'])
        evidence.update(d, reasons=reasons)
        section.update(cut=evidence, preparation={}, state='cut')
        table = 'cut_receipt'
    elif kind == 'prep':
        require('cut' in section and not sealed, 'PREPARATION_NOT_ALLOWED')
        job = d['action']
        require(job in ('clean', 'dry', 'wet'))
        evidence.update(action=job, cut=section['cut']['event_id'])
        if job == 'clean':
            section['preparation'] = {'clean': evidence}
        elif job == 'wet':
            section['preparation'] = {'wet': evidence}
        else:
            prep = section['preparation']
            require('clean' in prep, 'CLEANING_MISSING')
            evidence['clean'] = prep['clean']['event_id']
            prep['dry'] = evidence
        section['state'] = 'cut' if prep_reasons(section, rules, s.minute) else 'ready'
        table = 'preparation_event'
    elif kind == 'seal':
        require(not sealed, 'ALREADY_SEALED')
        amount = integer(d['volume'], 1)
        base = integer(d['substrate_temperature'])
        temp = integer(d['temperature'])
        batch_id = name(d['batch'])
        batch = s.get('sealant_batch', batch_id)
        spec = s.get('sealant_spec', batch['spec'])
        reasons = prep_reasons(section, rules, s.minute)
        if s.minute >= batch['expires']:
            reasons.append('SEALANT_EXPIRED')
        if not inside(temp, spec['temperature']):
            reasons.append('SEALANT_TEMPERATURE')
        if amount > batch['remaining']:
            reasons.append('INSUFFICIENT_SEALANT')
        evidence.update(d, spec=batch['spec'], strain=spec['strain'], substrate_temperature=base,
                        targets=section['targets'])
        if 'cut' in section:
            cut = section['cut']
            volume = cut['width'] * cut['depth'] * cut['length']
            limits = curing.volume_limits(volume)
            if not inside(amount, limits):
                reasons.append('SEAL_VOLUME')
            evidence.update(width=cut['width'], cut=cut['event_id'], cavity_volume=volume,
                            volume_limits=list(map(exact, limits)), preparation=section['preparation'])
            evidence['endpoints'], failed = adaptation(section, rules, evidence)
            reasons.extend(failed)
        if reasons:
            raise Rejection(*reasons, detail=evidence)
        batch['remaining'] -= amount
        s.put('sealant_batch', batch_id, batch)
        s.postings(key('sealant_batch', batch_id), 'seal', -amount, batch['remaining'], joint=obj, section=cid)
        section.update(seal=evidence, state='curing', adaptation=evidence['endpoints'])
        table = 'seal_event'
    elif kind == 'thermal':
        targets = interval(d['targets'])
        section.update(targets=list(map(exact, targets)), observed=True)
        evidence['targets'] = section['targets']
        if sealed:
            endpoints, reasons = adaptation(section, rules, sealed)
            evidence.update(endpoints=endpoints, reasons=reasons)
            section['adaptation'] = endpoints
            if reasons:
                section.update(state='refit-required', refit_reasons=reasons)
        table = 'thermal_observation'
    elif kind == 'cure':
        require(state == 'curing', 'NOT_CURING')
        start, end = integer(d['start'], 0), integer(d['end'], 0)
        require(sealed['minute'] <= start < end <= s.minute, 'INVALID_CURE_INTERVAL')
        require(start >= section.get('last_cure_end', sealed['minute']), 'CURE_OVERLAP')
        temp = integer(d['temperature'])
        minutes = curing.contribution(start, end, temp, rules)
        section.update(cured=section['cured'] + minutes, last_cure_end=end)
        evidence.update(d, effective_minutes=minutes, cumulative=section['cured'])
        if not minutes:
            reasons = ['CURE_TEMPERATURE']
        table = 'cure_interval'
    elif kind == 'finish':
        require(state in ('curing', 'refit-required'), 'NOT_CURING')
        remaining = max(0, rules['cure_minutes'] - section['cured'])
        evidence.update(remaining=remaining, cured=section['cured'], seal=sealed['event_id'],
                        endpoints=section['adaptation'])
        if remaining:
            reasons.append('CURE_INCOMPLETE')
        if state == 'refit-required':
            reasons.extend(['REFIT_REQUIRED', *section['refit_reasons']])
        if reasons:
            raise Rejection(*reasons, detail=evidence)
        section.update(state='complete', finish=evidence)
        table = 'finish_decision'
    else:
        require(state == 'refit-required', 'REFIT_NOT_REQUIRED')
        require(integer(d['volume'], 1) == sealed['volume'], 'REMOVAL_VOLUME_MISMATCH')
        next_rule = name(d.get('rule', version))
        next_rules = s.get('joint_rule', next_rule)
        evidence.update(waste_volume=sealed['volume'], seal=sealed['event_id'], next_version=next_rule,
                        next_generation=g + 1)
        new = {k: section[k] for k in ('id', 'joint', 'span', 'length', 'source', 'targets')}
        if not section.get('observed'):
            temp = section['source']['temperature']
            temp = fraction(temp) if isinstance(temp, dict) else temp
            new['targets'] = [exact(temp + x) for x in next_rules['offsets']]
        else:
            new['observed'] = True
        new.update(generation=g + 1, rule=next_rule, state='awaiting-cut', cured=0)
        s.put('joint_section', key(obj, cid, g + 1), new, new=True)
        joint['sections'][cid] = g + 1
        s.put('joint', obj, joint)
        section.update(state='removed', removal=evidence)
        table = 'removal_receipt'
    s.record(table, owner, g, receipt_id, evidence)
    s.put('joint_section', identity, section)
    if kind in ('thermal', 'remove', 'finish'):
        isolation.refresh(s, joint_id=obj)
    return version, reasons, evidence


COMMANDS = {'publish-rule': rule, 'publish-sealant': sealant_spec, 'sealant-batch': sealant_batch,
            'substrate': substrate, 'open': open_joint}
for operation in ('cut', 'prep', 'seal', 'thermal', 'cure', 'finish', 'remove'):
    COMMANDS[operation] = lambda s, o, d, g, op=operation: action(s, o, d, g, op)
