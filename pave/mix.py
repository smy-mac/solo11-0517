"""Actual wet inventory debits and exact batch qualification."""
from fractions import Fraction
from .store import (array, exact, fields, fraction, inside, integer,
                    interval, key, name, rational, require)


def recipe(s, obj, d, gen):
    fields(d, 'sieves binder_ratio mass_range temperature heat_capacity evaporation')
    holes = []
    for entry in array(d['sieves']):
        opening, bounds = array(entry, 2)
        holes.append(integer(opening, 1))
        interval(bounds, lambda x: integer(x, 0, 10000))
    require(holes == sorted(set(holes)))
    interval(d['binder_ratio'], lambda x: rational(x, 0))
    interval(d['mass_range'], lambda x: rational(x, 0))
    interval(d['temperature'])
    require(type(d['heat_capacity']) is dict and d['heat_capacity'])
    for component, capacity in d['heat_capacity'].items():
        name(component)
        require(rational(capacity) > 0)
    rational(d['evaporation'], 0)
    s.put('recipe_version', obj, d, new=True)
    return obj, [], d


def grading(s, obj, d, gen):
    fields(d, 'sieves passing')
    holes = [integer(x, 1) for x in array(d['sieves'])]
    passing = [integer(x, 0, 10000) for x in array(d['passing'], len(holes))]
    require(holes == sorted(set(holes)) and passing == sorted(passing))
    s.put('grading_version', obj, d, new=True)
    return obj, [], d


def source(s, obj, d, table):
    fields(d, 'mass component' + (' grading' if table == 'aggregate_bin' else ''))
    remaining = integer(d['mass'], 0)
    name(d['component'])
    version = None
    if table == 'aggregate_bin':
        version = name(d['grading'])
        s.get('grading_version', version)
    value = dict(d, remaining=remaining, id=obj)
    s.put(table, obj, value, new=True)
    s.postings(key(table, obj), 'initial', remaining, remaining)
    return version, [], value


def produce(s, obj, d, gen):
    fields(d, 'recipe', 'plan')
    version = name(d['recipe'])
    s.get('recipe_version', version)
    if 'plan' in d:
        fields(d['plan'], '', 'target_mass sources')
        if 'target_mass' in d['plan']:
            integer(d['plan']['target_mass'], 1)
        if 'sources' in d['plan']:
            for ref in array(d['plan']['sources']):
                fields(ref, 'kind source')
                require(ref['kind'] in ('aggregate_bin', 'binder_lot'))
                s.get(ref['kind'], name(ref['source']))
    batch = dict(d, id=obj, state='in-pot', remaining=exact(0))
    s.put('mix_batch', obj, batch, new=True)
    return version, [], batch


def charge(s, obj, d, gen):
    fields(d, 'id lines')
    identity = name(d['id'])
    batch = s.get('mix_batch', obj)
    require(batch['state'] in ('in-pot', 'held'), 'BATCH_CLOSED')
    rule = s.get('recipe_version', batch['recipe'])
    lines = []
    for line in array(d['lines']):
        fields(line, 'kind source mass temperature', 'moisture')
        kind = line['kind']
        require(kind in ('aggregate_bin', 'binder_lot'))
        aggregate = kind == 'aggregate_bin'
        require(('moisture' in line) == aggregate)
        source_id = name(line['source'])
        material = s.get(kind, source_id)
        mass = integer(line['mass'], 1)
        integer(line['temperature'])
        require(material['remaining'] >= mass, 'INSUFFICIENT_STOCK')
        component = material['component']
        require(component in rule['heat_capacity'], 'MISSING_HEAT_CAPACITY')
        snapshot = dict(line, heat_capacity=rule['heat_capacity'][component], component=component)
        if aggregate:
            moisture = integer(line['moisture'], 0, 9999)
            grade = s.get('grading_version', material['grading'])
            require(grade['sieves'] == [hole for hole, _ in rule['sieves']], 'SIEVE_SET_MISMATCH')
            snapshot.update(passing=grade['passing'], grading=material['grading'],
                            dry=exact(Fraction(mass * (10000 - moisture), 10000)))
        material['remaining'] -= mass
        s.put(kind, source_id, material)
        s.postings(key(kind, source_id), len(lines), -mass, material['remaining'], batch=obj)
        lines.append(snapshot)
    receipt = dict(id=identity, event_id=s.event_id, minute=s.minute, lines=lines)
    s.record('actual_charge', obj, 0, identity, receipt)
    s.put('mix_batch', obj, dict(batch, last_charge=s.seq))
    return batch['recipe'], [], receipt


def totalize(charges):
    dry = water = binder = heat = capacity = 0
    aggregates = []
    for receipt in charges:
        for line in receipt['lines']:
            mass = line['mass']
            if line['kind'] == 'aggregate_bin':
                solid = fraction(line['dry'])
                dry += solid
                water += mass - solid
                aggregates.append((solid, line['passing']))
            else:
                solid = mass
                binder += mass
            contribution = solid * rational(line['heat_capacity'])
            capacity += contribution
            heat += contribution * line['temperature']
    return dry, water, binder, heat, capacity, aggregates


def assess(rule, charges):
    """Qualify the exact totals of any charge history without recording an event."""
    dry, water, binder, heat, capacity, aggregates = totalize(charges)
    mass = dry + binder
    evaporation = water * rational(rule['evaporation'])
    result = {k: exact(v) for k, v in dict(dry=dry, water=water, binder=binder, mass=mass,
                                          heat=heat, evaporation=evaporation, capacity=capacity,
                                          net_heat=heat - evaporation).items()}
    reasons = []
    if not dry:
        reasons.append('NO_DRY_AGGREGATE')
    if not binder:
        reasons.append('NO_BINDER')
    sieve_results = []
    if dry:
        for index, (hole, bounds) in enumerate(rule['sieves']):
            passing = sum(solid * rates[index] for solid, rates in aggregates) / dry
            code = [] if inside(passing, bounds) else ['SIEVE_LOW' if passing < bounds[0] else 'SIEVE_HIGH']
            reasons.extend(code)
            sieve_results.append(dict(sieve=hole, passing=exact(passing), bounds=bounds, reasons=code))
        ratio = Fraction(binder) / dry
        result['binder_ratio'] = exact(ratio)
        if not inside(ratio, list(map(rational, rule['binder_ratio']))):
            reasons.append('BINDER_RATIO')
    result['sieves'] = sieve_results
    if not inside(mass, list(map(rational, rule['mass_range']))):
        reasons.append('BATCH_MASS')
    if capacity:
        temperature = (heat - evaporation) / capacity
        result['temperature'] = exact(temperature)
        if not inside(temperature, rule['temperature']):
            reasons.append('BATCH_TEMPERATURE')
    else:
        reasons.append('NO_HEAT_CAPACITY')
    result['reasons'] = reasons
    return result


def release(s, obj, d, gen):
    fields(d)
    batch = s.get('mix_batch', obj)
    require(batch['state'] in ('in-pot', 'held'), 'BATCH_CLOSED')
    require(batch['state'] != 'held' or batch.get('last_charge') != batch.get('assessed_charge'),
            'ADDITIONAL_CHARGE_REQUIRED')
    rule = s.get('recipe_version', batch['recipe'])
    result = assess(rule, s.history('actual_charge', obj))
    reasons = result.pop('reasons')
    mass = fraction(result['mass'])
    result.update(event_id=s.event_id, minute=s.minute, reasons=reasons, version=batch['recipe'])
    batch.update(state='held' if reasons else 'released', decision=result,
                 assessed_charge=batch.get('last_charge'))
    if not reasons:
        batch.update(remaining=exact(mass), temperature=result['temperature'])
        s.postings(key('mix_batch', obj), 'release', mass, mass)
    s.record('batch_decision', obj, 0, s.event_id, result)
    s.put('mix_batch', obj, batch)
    return batch['recipe'], reasons, result


def discard(s, obj, d, gen):
    fields(d)
    batch = s.get('mix_batch', obj)
    require(batch['state'] in ('in-pot', 'held'), 'BATCH_CLOSED')
    dry, water, binder, *_ = totalize(s.history('actual_charge', obj))
    loss = dict(water=exact(water), solids=exact(dry + binder), minute=s.minute, event_id=s.event_id)
    s.record('removal_receipt', key('mix_batch', obj), 0, s.event_id, loss)
    s.put('mix_batch', obj, dict(batch, state='discarded', loss=loss))
    return batch['recipe'], [], loss


COMMANDS = {'publish-recipe': recipe, 'publish-grading': grading, 'produce': produce,
            'aggregate-bin': lambda s, o, d, g: source(s, o, d, 'aggregate_bin'),
            'binder-lot': lambda s, o, d, g: source(s, o, d, 'binder_lot'),
            'charge': charge, 'release-batch': release, 'discard': discard}
