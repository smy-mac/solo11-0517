"""Executable top-up sheets: plan sampling branches, then commit and release.

A sheet is opened only for a batch already held by a nonconforming release
decision.  It lists candidate aggregate bins, one binder lot with a known
temperature, integer charging steps and limits for every source, and the joint
field conditions that may still occur.  Each condition is one complete row of
moisture/temperature readings, one reading per bin.  A single sampling pass
returns both readings of one bin, and the sheet may use one or two bins.

The sheet is a decision tree.  A branch either holds the batch, commits a
specific charge, or spends a remaining sample on one more bin.  Every charge
must qualify under all rows that the samples so far cannot distinguish; rows
are never split apart and recombined.  A charge may draw from several bins,
but only from the bins this branch has actually sampled.
Opening a sheet neither reserves stock nor changes the batch's state.

Confirmation checks that the submitted readings walk a signed branch, that the
charge lines are exactly that branch's instruction, that the batch's actual
charge and release basis have not moved since the sheet was opened, and that
the remaining stock still covers the instruction.  It then performs the actual
charge and the official release in the same write transaction, so a shortage
rolls back every line rather than debiting the part that happens to fit.
"""
from fractions import Fraction
from math import ceil, floor

from . import mix
from .store import (array, exact, fields, fraction, integer, name, rational,
                    require)

MAX_BRANCH_NODES = 4096


def _reading(row, source):
    return row[source]['moisture'], row[source]['temperature']


def _material(s, rule, source, kind):
    material = s.get(kind, source)
    component = material['component']
    require(component in rule['heat_capacity'], 'MISSING_HEAT_CAPACITY')
    passing = None
    if kind == 'aggregate_bin':
        grade = s.get('grading_version', material['grading'])
        require(grade['sieves'] == [hole for hole, _ in rule['sieves']], 'SIEVE_SET_MISMATCH')
        passing = grade['passing']
    return dict(source=source, component=component,
                heat_capacity=rule['heat_capacity'][component],
                stock=material['remaining'], passing=passing)


def _candidate(cfg, row, chosen, binder):
    """Synthesize the charge receipt that the real charge handler would store."""
    lines = []
    for source, mass in chosen:
        moisture = row[source]['moisture']
        config = cfg['bin_config'][source]
        lines.append(dict(kind='aggregate_bin', source=source, mass=mass, moisture=moisture,
                          temperature=row[source]['temperature'],
                          dry=exact(Fraction(mass * (10000 - moisture), 10000)),
                          passing=config['passing'], component=config['component'],
                          heat_capacity=config['heat_capacity']))
    if binder:
        config = cfg['binder_config']
        lines.append(dict(kind='binder_lot', source=config['source'], mass=binder,
                          temperature=cfg['binder_temperature'], component=config['component'],
                          heat_capacity=config['heat_capacity']))
    return dict(lines=lines)


def _qualifies(cfg, group, chosen, binder):
    for index in group:
        receipt = _candidate(cfg, cfg['rows'][index], chosen, binder)
        if mix.assess(cfg['rule'], cfg['base'] + [receipt])['reasons']:
            return False
    return True


def _binder_interval(cfg, group, chosen):
    """Integer binder counts allowed by mass range and ratio in every row.

    Ratio and mass decide the binder count for each row once the aggregate
    masses are fixed.  The intersection can be empty, or can contain values
    that fail another sieve or temperature check; those are tested separately.
    """
    rule = cfg['rule']
    mass_lo, mass_hi = map(rational, rule['mass_range'])
    ratio_lo, ratio_hi = map(rational, rule['binder_ratio'])
    low, high = None, None
    for index in group:
        row = cfg['rows'][index]
        dry = cfg['dry0'] + sum(mass * Fraction(10000 - row[source]['moisture'], 10000)
                                for source, mass in chosen)
        start = max(Fraction(0), ratio_lo * dry - cfg['binder0'],
                    mass_lo - dry - cfg['binder0'])
        end = min(Fraction(cfg['binder_limit']), ratio_hi * dry - cfg['binder0'],
                  mass_hi - dry - cfg['binder0'])
        start, end = ceil(start), floor(end)
        low = start if low is None else max(low, start)
        high = end if high is None else min(high, end)
    return low, high


def _dry_bounds(cfg):
    """The aggregate total inside which a qualifying binder count could exist."""
    rule = cfg['rule']
    mass_lo, mass_hi = map(rational, rule['mass_range'])
    ratio_lo, ratio_hi = map(rational, rule['binder_ratio'])
    bounds = {}
    for index in range(len(cfg['rows'])):
        low = max(Fraction(0), mass_lo - cfg['binder0'] - cfg['binder_limit'])
        high = mass_hi - cfg['binder0']
        if ratio_hi > 0:
            low = max(low, Fraction(cfg['binder0']) / ratio_hi)
        bounds[index] = (low, high)
    return bounds


def _search(cfg, group, sources=None):
    """Find the charge that qualifies under every row of the group.

    Only ``sources`` (the bins already sampled on this branch) may be drawn
    from; an unsampled bin has no verified moisture or temperature.  The
    instruction using the least wet aggregate mass wins, then the least binder,
    then the masses in bin order.  Inventory is only read, never debited.
    """
    names = [config['source'] for config in cfg['bins']
             if sources is None or config['source'] in sources]
    choices = []
    for config in cfg['bins']:
        if config['source'] not in names:
            continue
        ceiling = min(config['limit'], config['stock'])
        choices.append([n * config['step'] for n in range(ceiling // config['step'] + 1)])
    bounds = _dry_bounds(cfg)
    # Dry aggregate still reachable from the rest of this branch's bins.
    reach = [dict() for _ in range(len(names) + 1)]
    for position in range(len(names), -1, -1):
        for index in group:
            if position == len(names):
                reach[position][index] = 0
            else:
                config = cfg['bin_config'][names[position]]
                top = (min(config['limit'], config['stock']) // config['step']) * config['step']
                reach[position][index] = (
                    reach[position + 1][index]
                    + Fraction(top * (10000 - cfg['rows'][index][config['source']]['moisture']), 10000))
    added = {index: Fraction(0) for index in group}
    best = [None]

    def consider(chosen, wet):
        low, high = _binder_interval(cfg, group, chosen)
        if low is None or high is None or low > high:
            return
        start = ceil(max(0, low) / cfg['binder_step']) * cfg['binder_step']
        stop = floor(max(0, high) / cfg['binder_step']) * cfg['binder_step']
        for binder in range(start, stop + 1, cfg['binder_step']):
            if _qualifies(cfg, group, chosen, binder):
                rank = (wet, binder, tuple(mass for _, mass in chosen))
                if best[0] is None or rank < best[0][0]:
                    best[0] = (rank, list(chosen), binder)
                return

    def recurse(position, chosen, wet):
        if position == len(names):
            consider(chosen, wet)
            return
        config = cfg['bin_config'][names[position]]
        source = names[position]
        for mass in choices[position]:
            growing = {}
            for index in group:
                growing[index] = added[index] + Fraction(
                    mass * (10000 - cfg['rows'][index][source]['moisture']), 10000)
                if cfg['dry0'] + growing[index] > bounds[index][1]:
                    break
            else:
                reach_row = reach[position + 1]
                if all(cfg['dry0'] + growing[index] + reach_row[index] >= bounds[index][0]
                       for index in group):
                    chosen.append((source, mass))
                    saved = dict(added)
                    added.update(growing)
                    recurse(position + 1, chosen, wet + mass)
                    added.clear()
                    added.update(saved)
                    chosen.pop()

    recurse(0, [], 0)
    if best[0] is None:
        return None
    _, chosen, binder = best[0]
    return chosen, binder


def _build_node(cfg, source, group, sampled, samples_left, depth):
    readings = {}
    for index in group:
        readings.setdefault(_reading(cfg['rows'][index], source), []).append(index)
    branches = []
    coverage, max_wet = [], Fraction(0)
    for reading in sorted(readings):
        subset = readings[reading]
        found = _search(cfg, subset, sampled)
        branch = dict(source=source, moisture=reading[0], temperature=reading[1],
                      scenarios=list(subset))
        if found is not None:
            chosen, binder = found
            branch['action'] = 'charge'
            branch['charge'] = dict(lines=_line(chosen, binder, cfg['binder_config']['source']),
                                    wet_aggregate=exact(_wet(chosen)))
            coverage.extend(subset)
            max_wet = max(max_wet, _wet(chosen))
        else:
            options = []
            if samples_left and depth < MAX_BRANCH_NODES:
                for other in cfg['bin_names']:
                    if other in sampled:
                        continue
                    parts = {}
                    for index in subset:
                        parts.setdefault(_reading(cfg['rows'][index], other), []).append(index)
                    if len(parts) < 2:
                        continue
                    child = _build_node(cfg, other, subset, sampled | {other},
                                        samples_left - 1, depth + 1)
                    if child['coverage']:
                        options.append(child)
                        coverage.extend(child['coverage'])
                        max_wet = max(max_wet, fraction(child['max_wet']))
            if options:
                branch['action'] = 'sample'
                branch['options'] = options
            else:
                branch['action'] = 'hold'
                branch['reasons'] = ['TOPUP_HOLD']
        branches.append(branch)
    return dict(source=source, branches=branches, coverage=sorted(set(coverage)),
                max_wet=exact(max_wet))


def _wet(chosen):
    return sum(mass for _, mass in chosen)


def _plan(cfg, source, samples):
    tree = _build_node(cfg, source, list(range(len(cfg['rows']))), {source}, samples - 1, 0)
    return dict(first=source, coverage=tree['coverage'], max_wet=tree['max_wet'], tree=tree)


def _line(chosen, binder, binder_source):
    lines = [dict(kind='aggregate_bin', source=source, mass=mass)
             for source, mass in chosen if mass]
    if binder:
        lines.append(dict(kind='binder_lot', source=binder_source, mass=binder))
    return lines


def _basis(batch):
    decision = batch.get('decision') or {}
    return dict(state=batch['state'], last_charge=batch.get('last_charge'),
                assessed_charge=batch.get('assessed_charge'),
                decision_event=decision.get('event_id'))


def _parse(s, obj, d):
    fields(d, 'id bins binder scenarios', 'samples')
    identity = name(d['id'])
    samples = integer(d.get('samples', 1), 1, 2)
    batch = s.get('mix_batch', obj)
    require(batch['state'] == 'held' and batch.get('decision') and
            batch['decision'].get('reasons'), 'TOPUP_NOT_HELD')
    require(identity not in batch.get('topups', {}), 'DUPLICATE_OBJECT')
    rule = s.get('recipe_version', batch['recipe'])
    bins = []
    names = []
    for descriptor in array(d['bins']):
        fields(descriptor, 'source step limit')
        source = name(descriptor['source'])
        require(source not in names, 'DUPLICATE_OBJECT')
        names.append(source)
        config = _material(s, rule, source, 'aggregate_bin')
        config.update(step=integer(descriptor['step'], 1),
                      limit=integer(descriptor['limit'], 1))
        bins.append(config)
    fields(d['binder'], 'source temperature step limit')
    binder = _material(s, rule, name(d['binder']['source']), 'binder_lot')
    binder.update(temperature=integer(d['binder']['temperature']),
                  step=integer(d['binder']['step'], 1),
                  limit=integer(d['binder']['limit'], 1))
    rows = []
    for row in array(d['scenarios']):
        require(type(row) is dict and set(row) == set(names))
        cells = {}
        for source in names:
            fields(row[source], 'moisture temperature')
            cells[source] = dict(moisture=integer(row[source]['moisture'], 0, 9999),
                                 temperature=integer(row[source]['temperature']))
        rows.append(cells)
    require(len(rows) >= 1)
    return identity, samples, batch, rule, bins, binder, rows


def _config(s, sheet, rule):
    """Live view of a signed sheet, re-reading sources for stock and grading."""
    names = [entry['source'] for entry in sheet['bins']]
    bins = []
    for entry in sheet['bins']:
        config = _material(s, rule, entry['source'], 'aggregate_bin')
        config.update(step=entry['step'], limit=entry['limit'])
        bins.append(config)
    binder = _material(s, rule, sheet['binder']['source'], 'binder_lot')
    binder.update(temperature=sheet['binder']['temperature'],
                  step=sheet['binder']['step'], limit=sheet['binder']['limit'])
    return dict(rule=rule, base=[], dry0=0, binder0=0, rows=sheet['scenarios'],
                bins=bins, bin_names=names,
                bin_config={config['source']: config for config in bins},
                binder_config=binder, binder_temperature=binder['temperature'],
                binder_limit=min(binder['limit'], binder['stock']),
                binder_step=binder['step'])


def open_sheet(s, obj, d, g):
    identity, samples, batch, rule, bins, binder, rows = _parse(s, obj, d)
    base = s.history('actual_charge', obj)
    dry0, _, binder0, *_ = mix.totalize(base)
    cfg = dict(rule=rule, base=base, dry0=dry0, binder0=binder0, rows=rows,
               bins=bins, bin_names=[config['source'] for config in bins],
               bin_config={config['source']: config for config in bins},
               binder_config=binder, binder_temperature=binder['temperature'],
               binder_limit=min(binder['limit'], binder['stock']),
               binder_step=binder['step'])
    plans = [_plan(cfg, source, samples) for source in cfg['bin_names']]
    best = _recommend(plans)
    for plan in plans:
        plan['recommended'] = False
    plans[best]['recommended'] = True
    sheet = dict(id=identity, event_id=s.event_id, minute=s.minute, version=batch['recipe'],
                 samples=samples,
                 bins=[{k: config[k] for k in ('source', 'step', 'limit')} for config in bins],
                 binder=dict(source=binder['source'], temperature=binder['temperature'],
                             step=binder['step'], limit=binder['limit']),
                 scenarios=rows, plans=plans, recommended=plans[best]['first'],
                 basis=_basis(batch))
    s.put('mix_batch', obj, dict(batch, topups=dict(batch.get('topups', {}), **{identity: sheet})))
    summary = dict(sheet=identity, samples=samples,
                   recommended=dict(first=plans[best]['first'],
                                    coverage=plans[best]['coverage'],
                                    max_wet=plans[best]['max_wet']),
                   plans=[dict(first=p['first'], coverage=p['coverage'], max_wet=p['max_wet'],
                               recommended=p['recommended'], tree=p['tree']) for p in plans])
    return batch['recipe'], [], summary


def _recommend(plans):
    """Most conditions saved; ties go to the smaller largest wet-aggregate use."""
    return max(range(len(plans)),
               key=lambda i: (len(plans[i]['coverage']), -fraction(plans[i]['max_wet']), -i))


def _walk(sheet, samples):
    """Follow the signed readings from the first sample down to one branch."""
    branches = None
    node = None
    for position, step in enumerate(array(samples)):
        fields(step, 'source moisture temperature')
        source = name(step['source'])
        moisture = integer(step['moisture'], 0, 9999)
        temperature = integer(step['temperature'])
        if position == 0:
            candidates = [plan['tree'] for plan in sheet['plans'] if plan['tree']['source'] == source]
            require(len(candidates) == 1, 'TOPUP_BRANCH_MISMATCH')
            node = candidates[0]
        else:
            options = [option for option in node.get('options', [])
                       if option['source'] == source]
            require(len(options) == 1, 'TOPUP_BRANCH_MISMATCH')
            node = options[0]
        branches = node['branches']
        matched = [branch for branch in branches
                   if branch['moisture'] == moisture and branch['temperature'] == temperature]
        require(len(matched) == 1, 'TOPUP_BRANCH_MISMATCH')
        node = matched[0]
    require(node is not None, 'TOPUP_BRANCH_MISMATCH')
    require(node['action'] in ('charge', 'hold'), 'TOPUP_BRANCH_INCOMPLETE')
    return node


def _match_charge(cfg, node, lines):
    """Require exactly the signed instruction, read from one complete row."""
    required = {line['source']: line for line in node['charge']['lines']}
    found = {}
    for line in array(lines):
        fields(line, 'kind source mass temperature', 'moisture')
        kind = line['kind']
        require(kind in ('aggregate_bin', 'binder_lot'), 'TOPUP_CHARGE_MISMATCH')
        source = name(line['source'])
        require(source not in found, 'DUPLICATE_OBJECT')
        found[source] = dict(line)
        aggregate = kind == 'aggregate_bin'
        require(('moisture' in line) == aggregate, 'TOPUP_CHARGE_MISMATCH')
        integer(line['mass'], 1)
        integer(line['temperature'])
        if aggregate:
            integer(line['moisture'], 0, 9999)
    require(set(found) == set(required), 'TOPUP_CHARGE_MISMATCH')
    for source, line in found.items():
        wanted = required[source]
        require(line['kind'] == wanted['kind'] and line['mass'] == wanted['mass'],
                'TOPUP_CHARGE_MISMATCH')
    aggregates = [line for line in found.values() if line['kind'] == 'aggregate_bin']
    if aggregates:
        consistent = [index for index in node['scenarios']
                      if all(cfg['rows'][index][line['source']]['moisture'] == line['moisture'] and
                             cfg['rows'][index][line['source']]['temperature'] == line['temperature']
                             for line in aggregates)]
        require(consistent, 'TOPUP_READING_MISMATCH')
    binder = found.get(cfg['binder_config']['source'])
    if binder is not None:
        require(binder['temperature'] == cfg['binder_temperature'], 'TOPUP_READING_MISMATCH')
    return [found[source] for source in found]


def confirm(s, obj, d, g):
    fields(d, 'id samples lines')
    identity = name(d['id'])
    batch = s.get('mix_batch', obj)
    stored = batch.get('topups', {}).get(identity, {}).get('confirmation')
    if stored is not None and stored['event_id'] == s.event_id:
        return batch['recipe'], [], stored
    sheet = batch.get('topups', {}).get(identity)
    require(sheet is not None, 'MISSING_SOURCE')
    require(batch['state'] == 'held' and _basis(batch) == sheet['basis'], 'TOPUP_BASIS_CHANGED')
    node = _walk(sheet, d['samples'])
    require(node['action'] == 'charge', *node.get('reasons', ['TOPUP_HOLD']))
    rule = s.get('recipe_version', batch['recipe'])
    cfg = _config(s, sheet, rule)
    lines = _match_charge(cfg, node, d['lines'])
    charge_id = name(f'{identity}:commit')
    sample = dict(id=identity, event_id=s.event_id, minute=s.minute, samples=list(d['samples']),
                  sheet=sheet['event_id'], branch=dict(
                      source=node['source'], moisture=node['moisture'],
                      temperature=node['temperature'], scenarios=node['scenarios'],
                      charge=node['charge']['lines']), charge_id=charge_id)
    s.record('topup_sample', obj, 0, identity, sample)
    _, _, charges = mix.charge(s, obj, dict(id=charge_id, lines=lines), None)
    decision = mix.release(s, obj, {}, None)[2]
    require(decision['reasons'] == [], *decision['reasons'])
    receipt = dict(sample, charge=charges, decision=decision)
    live = s.get('mix_batch', obj, ordered=False)
    done = dict(live.get('topups', {}))
    done[identity] = dict(done[identity], confirmation=receipt)
    s.put('mix_batch', obj, dict(live, topups=done))
    return live['recipe'], [], receipt


COMMANDS = {'plan': open_sheet, 'confirm': confirm}
