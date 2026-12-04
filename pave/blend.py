"""Cell-by-cell blend tickets (合铺单) over already released pots.

A blend ticket is signed only after an exact integer-gram allocation covering
*every* ticket cell has been found.  Signing records the suggested allocation
and its exact basis; it never debits stock and never reserves a pot.

Daily operating mode chosen here: the signed ticket is a **realizable range**
certificate (可兑现范围), not a fixed per-pot gram sheet.  At the gate a cell
may be weighed with any per-pot integer grams the scale actually uses, provided:

1. the cell's own blended composition meets its designated recipe's sieve
   limits and binder ratio, and its mass gives a thickness inside the bound
   strip rule;
2. after deducting those actual grams, the live pot balances still admit an
   exact feasible integer allocation for every not-yet-laid ticket cell.

The gate receipt records the actual grams and the residual allocation that
justified acceptance, so the signature plus the receipt explain what was
released against which remaining mix.

Composition is taken solely from the released decision recorded by
:mod:`pave.mix`.  The same pot is treated as uniformly mixed: drawing ``x``
whole grams carries ``x / M`` of the pot's original released mass ``M`` as dry
aggregate, binder and each sieve hole's dry passing amount.  All rates stay
:class:`fractions.Fraction`; display rounding happens only through
:func:`pave.store.exact`.
"""
from fractions import Fraction

from . import strip
from .store import (Rejection, array, exact, fields, fraction, inside, integer,
                    key, name, rational, require)

MODE = 'feasible-range'


# ---------------------------------------------------------------------------
# Composition model
# ---------------------------------------------------------------------------

class Source:
    """Known-composition released pot, with per-gram carry coefficients."""

    def __init__(self, batch):
        self.id = batch['id']
        decision = batch.get('decision')
        if batch.get('state') != 'released' or not isinstance(decision, dict):
            raise Rejection('BATCH_NOT_RELEASED' if batch.get('state') != 'released'
                             else 'BLEND_SOURCE_EVIDENCE_MISSING')
        rows = decision.get('sieves')
        if not array(rows) or any('passing' not in row or 'sieve' not in row for row in rows):
            raise Rejection('BLEND_SOURCE_EVIDENCE_MISSING')
        self.mass = fraction(decision['mass'])
        self.dry = fraction(decision['dry'])
        self.binder = fraction(decision['binder'])
        require(self.mass > 0 and self.dry > 0 and self.binder > 0,
                'BLEND_SOURCE_EVIDENCE_MISSING')
        self.remain = fraction(batch['remaining'])
        # aperture (integer mm / micron code) -> cumulative passing in basis points
        self.passing = {integer(row['sieve'], 1): fraction(row['passing']) for row in rows}
        self.dry_coef = self.dry / self.mass
        self.binder_coef = self.binder / self.mass


def known_source(s, pot_id):
    return Source(s.get('mix_batch', name(pot_id)))


def load_requirement(s, recipe_name):
    """Cell blend limits from a published mix recipe version."""
    recipe = s.get('recipe_version', name(recipe_name), ordered=False)
    holes = []
    for entry in array(recipe['sieves']):
        opening, bounds = array(entry, 2)
        hole = integer(opening, 1)
        low, high = array(bounds, 2)
        holes.append((hole, integer(low, 0, 10000), integer(high, 0, 10000)))
    binder_lo, binder_hi = map(rational, array(recipe['binder_ratio'], 2))
    return dict(recipe=recipe_name, holes=holes, binder=(binder_lo, binder_hi))


def thickness_for(cell, rule, mass):
    """Same thickness formula as compaction.decision (g, mm^2, g/cm^3 -> mm)."""
    return Fraction(mass * 1000, cell['area']) / rational(rule['density'])


def check_thickness(cell, rule, mass):
    thickness = thickness_for(cell, rule, mass)
    low, high = map(rational, rule['thickness'])
    if not inside(thickness, [low, high]):
        code = 'THICKNESS_LOW' if thickness < low else 'THICKNESS_HIGH'
        raise Rejection(code, detail=dict(thickness=exact(thickness),
                                          bounds=[exact(low), exact(high)]))
    return thickness


def evaluate(req, sources, vector):
    """Evaluate one integer draw vector against a cell requirement.

    ``vector[p]`` is the integer grams taken from global pot ``p``.  Returns a
    JSON-safe evidence dict; ``reasons`` is empty exactly when the blend passes.
    """
    dry = sum((x * src.dry_coef for x, src in zip(vector, sources)), Fraction(0))
    binder = sum((x * src.binder_coef for x, src in zip(vector, sources)), Fraction(0))
    reasons = []
    sieve_results = []
    for hole, low, high in req['holes']:
        used = [(x, src) for x, src in zip(vector, sources) if x]
        if any(hole not in src.passing for _, src in used):
            passing = None
            codes = ['SIEVE_EVIDENCE_MISSING']
            reasons.extend(codes)
        else:
            numerator = sum((x * src.dry_coef * src.passing[hole] for x, src in used),
                            Fraction(0))
            passing = numerator / dry if dry else Fraction(0)
            codes = [] if inside(passing, [low, high]) else (
                ['SIEVE_LOW'] if passing < low else ['SIEVE_HIGH'])
            reasons.extend(codes)
        sieve_results.append(dict(sieve=hole,
                                  passing=exact(passing) if passing is not None else None,
                                  bounds=[low, high], reasons=codes))
    ratio = binder / dry if dry else Fraction(0)
    br_low, br_high = req['binder']
    binder_codes = [] if inside(ratio, [br_low, br_high]) else ['BINDER_RATIO']
    reasons.extend(binder_codes)
    return dict(mass=sum(vector), dry=exact(dry), binder=exact(binder),
                binder_ratio=exact(ratio), binder_bounds=[exact(br_low), exact(br_high)],
                sieves=sieve_results, reasons=reasons)


# ---------------------------------------------------------------------------
# Exact integer feasibility solver
# ---------------------------------------------------------------------------

def _cell_candidates(req, sources):
    """All composition-feasible integer allocations for one cell (mass fixed)."""
    mass = req['mass']
    usable = [p for p, src in enumerate(sources)
              if all(hole in src.passing for hole, _, _ in req['holes'])]
    candidates = []
    if not usable:
        return candidates

    def leaf(chosen):
        vector = [0] * len(sources)
        for p, x in zip(usable, chosen):
            vector[p] = x
        evidence = evaluate(req, sources, vector)
        if not evidence['reasons']:
            candidates.append(dict(alloc={p: x for p, x in zip(usable, chosen) if x},
                                   vector=vector, evidence=evidence))

    def rec(pos, remaining, chosen):
        if pos == len(usable) - 1:
            if remaining >= 0:
                chosen.append(remaining)
                leaf(chosen)
                chosen.pop()
            return
        for x in range(0, remaining + 1):
            chosen.append(x)
            rec(pos + 1, remaining - x, chosen)
            chosen.pop()

    rec(0, mass, [])
    return candidates


def _fits(candidate, usage, capacities):
    for p, x in candidate['alloc'].items():
        if usage[p] + x > capacities[p]:
            return False
    return True


def solve(requirements, sources, capacities):
    """Find one whole-ticket integer allocation within pot capacities.

    Uses per-cell exact candidate enumeration plus MRV backtracking with
    capacity pruning.  Returns a list of candidate dicts aligned with
    ``requirements``, or ``None`` when no feasible complete allocation exists.
    """
    capacities = [Fraction(c) for c in capacities]
    all_candidates = [_cell_candidates(req, sources) for req in requirements]
    assignment = [None] * len(requirements)
    usage = [Fraction(0)] * len(sources)

    def search():
        best_i, best_feasible = -1, None
        for i, candidates in enumerate(all_candidates):
            if assignment[i] is not None:
                continue
            feasible = [c for c in candidates if _fits(c, usage, capacities)]
            if not feasible:
                return None
            if best_feasible is None or len(feasible) < len(best_feasible):
                best_i, best_feasible = i, feasible
                if len(feasible) == 1:
                    break
        if best_i == -1:
            return list(assignment)
        for candidate in best_feasible:
            for p, x in candidate['alloc'].items():
                usage[p] += x
            assignment[best_i] = candidate
            result = search()
            if result is not None:
                return result
            assignment[best_i] = None
            for p, x in candidate['alloc'].items():
                usage[p] -= x
        return None

    return search()


def serialize_solution(requirements, sources, solution):
    """Compact, JSON-safe witness plan keyed by cell id / pot id."""
    plan = {}
    basis = []
    for req, candidate in zip(requirements, solution):
        allocation = {sources[p].id: x for p, x in candidate['alloc'].items()}
        plan[req['cid']] = allocation
        basis.append(dict(cell=req['cid'], generation=req['generation'], mass=req['mass'],
                          recipe=req['recipe'], allocation=allocation,
                          thickness=exact(req['thickness']), mix=candidate['evidence']))
    return dict(mode=MODE, plan=plan, basis=basis)


# ---------------------------------------------------------------------------
# Ticket signing (blend.ticket)
# ---------------------------------------------------------------------------

def _ticket_cell(s, strip_id, descriptor, strip_index):
    cid = name(descriptor['cell'])
    mass = integer(descriptor['mass'], 1)
    generation = strip_index['cells'][cid]
    if 'generation' in descriptor:
        require(integer(descriptor['generation'], 1) == generation, 'STALE_GENERATION')
    cell = strip.current(s, strip_id, cid, generation)
    require(cell['state'] == 'awaiting-unload', 'CELL_ALREADY_UNLOADED')
    recipe_name = descriptor.get('recipe') or cell.get('blend_recipe')
    require(recipe_name is not None, 'BLEND_RECIPE_MISSING')
    requirement = load_requirement(s, recipe_name)
    rule = s.get('strip_rule', cell['rule'], ordered=False)
    thickness = check_thickness(cell, rule, mass)
    requirement.update(cid=cid, generation=generation, mass=mass,
                       area=cell['area'], rule=cell['rule'], thickness=thickness)
    return cell, requirement


def ticket(s, obj, d, gen):
    fields(d, 'strip cells pots')
    strip_id = name(d['strip'])
    strip_index = s.get('paving_strip', strip_id)
    pot_ids = [name(pot) for pot in array(d['pots'])]
    require(len(pot_ids) == len(set(pot_ids)), 'DUPLICATE_ALLOCATION')
    sources = [known_source(s, pot_id) for pot_id in pot_ids]

    requirements, ticket_cells, seen = [], [], set()
    for descriptor in array(d['cells']):
        fields(descriptor, 'cell mass', 'generation recipe')
        cid = name(descriptor['cell'])
        require(cid not in seen, 'DUPLICATE_ALLOCATION')
        seen.add(cid)
        cell, requirement = _ticket_cell(s, strip_id, descriptor, strip_index)
        requirements.append(requirement)
        ticket_cells.append(dict(cell=cid, generation=requirement['generation'],
                                 mass=requirement['mass'], recipe=requirement['recipe'],
                                 rule=requirement['rule'], status='pending',
                                 planned=None))

    solution = solve(requirements, sources, [src.remain for src in sources])
    require(solution is not None, 'BLEND_INFEASIBLE')
    witness = serialize_solution(requirements, sources, solution)
    used = [Fraction(0)] * len(sources)
    for candidate in solution:
        for p, x in candidate['alloc'].items():
            used[p] += x
    for entry, req, candidate in zip(ticket_cells, requirements, solution):
        entry['planned'] = {sources[p].id: x for p, x in candidate['alloc'].items()}

    ticket_record = dict(
        id=obj, strip=strip_id, mode=MODE, state='issued',
        pots=pot_ids, cells=ticket_cells, plan=witness['plan'], basis=witness['basis'],
        projected_remaining={pid: exact(src.remain - used[p])
                             for p, (pid, src) in enumerate(zip(pot_ids, sources))},
        issue_event=s.event_id, issue_minute=s.minute, gates=[])
    s.put('blend_ticket', obj, ticket_record, new=True)
    receipt = dict(ticket=obj, strip=strip_id, mode=MODE, plan=witness['plan'],
                   basis=witness['basis'],
                   pots=[dict(batch=pid, remaining=exact(src.remain),
                              projected=exact(src.remain - used[p]))
                         for p, (pid, src) in enumerate(zip(pot_ids, sources))])
    return None, [], receipt


# ---------------------------------------------------------------------------
# Gate acceptance (blend.unload): one cell, actual weighed grams
# ---------------------------------------------------------------------------

def _draws(d):
    draws, seen = [], set()
    for entry in array(d['draws']):
        fields(entry, 'batch mass')
        pid = name(entry['batch'])
        require(pid not in seen, 'DUPLICATE_ALLOCATION')
        seen.add(pid)
        draws.append((pid, integer(entry['mass'], 1)))
    return draws


def unload(s, obj, d, gen):
    fields(d, 'id cell temperature draws', 'ticket generation')
    gate_id = name(d['id'])
    ticket_id = name(d.get('ticket') or obj)
    generation = integer(gen if gen is not None else d.get('generation'), 1)
    temperature = integer(d['temperature'])
    cid = name(d['cell'])
    draws = _draws(d)

    ticket = s.get('blend_ticket', ticket_id)
    require(ticket.get('mode') == MODE, 'BLEND_MODE_UNKNOWN')
    strip_id = ticket['strip']
    entry = next((item for item in ticket['cells'] if item['cell'] == cid), None)
    require(entry is not None, 'BLEND_CELL_NOT_ON_TICKET')
    require(generation == entry['generation'], 'STALE_GENERATION')
    require(entry['status'] == 'pending', 'CELL_ALREADY_UNLOADED')

    cell = strip.current(s, strip_id, cid, generation)
    require(cell['state'] == 'awaiting-unload', 'CELL_ALREADY_UNLOADED')
    require(sum(mass for _, mass in draws) == entry['mass'], 'ALLOCATION_MISMATCH')

    pot_order = list(ticket['pots'])
    pot_index = {pid: p for p, pid in enumerate(pot_order)}
    require(all(pid in pot_index for pid, _ in draws), 'POT_NOT_ON_TICKET')

    batches = {pid: s.get('mix_batch', pid) for pid in pot_order}
    sources = [Source(batches[pid]) for pid in pot_order]
    vector = [0] * len(pot_order)
    for pid, mass in draws:
        vector[pot_index[pid]] = mass

    requirement = load_requirement(s, entry['recipe'])
    rule = s.get('strip_rule', cell['rule'], ordered=False)
    thickness = check_thickness(cell, rule, entry['mass'])
    requirement.update(cid=cid, generation=generation, mass=entry['mass'],
                       thickness=thickness)
    mix = evaluate(requirement, sources, vector)
    if mix['reasons']:
        raise Rejection(*mix['reasons'], detail=mix)

    debits = {pid: sum(mass for p, mass in draws if p == pid) for pid in pot_order}
    new_remaining = {}
    for pid in pot_order:
        remainder = fraction(batches[pid]['remaining']) - debits[pid]
        require(remainder >= 0, 'INSUFFICIENT_BATCH')
        new_remaining[pid] = remainder

    # Range-mode certificate: the unlaid cells must stay jointly fulfillable
    # from the balances left after this cell's actual debits.
    residual = None
    pending = [item for item in ticket['cells']
               if item['status'] == 'pending' and item['cell'] != cid]
    if pending:
        pending_reqs = []
        for item in pending:
            preq = load_requirement(s, item['recipe'])
            pcell = strip.current(s, strip_id, item['cell'], item['generation'])
            prulemap = s.get('strip_rule', pcell['rule'], ordered=False)
            pthickness = check_thickness(pcell, prulemap, item['mass'])
            preq.update(cid=item['cell'], generation=item['generation'],
                        mass=item['mass'], thickness=pthickness)
            pending_reqs.append(preq)
        solution = solve(pending_reqs, sources, [new_remaining[pid] for pid in pot_order])
        if solution is None:
            raise Rejection('BLEND_RESIDUAL_INFEASIBLE', detail=dict(
                mix=mix, cell=cid, actual={pid: mass for pid, mass in draws},
                balances={pid: exact(new_remaining[pid]) for pid in pot_order},
                pending_cells=[item['cell'] for item in pending]))
        residual = serialize_solution(pending_reqs, sources, solution)

    draw_evidence = [dict(batch=pid, mass=mass,
                          dry=exact(sources[pot_index[pid]].dry_coef * mass),
                          binder=exact(sources[pot_index[pid]].binder_coef * mass))
                     for pid, mass in draws]
    receipt = dict(id=gate_id, event_id=s.event_id, minute=s.minute, ticket=ticket_id,
                   strip=strip_id, mode=MODE, cell=cid, generation=generation,
                   temperature=temperature, mass=entry['mass'],
                   draws=draw_evidence, mix=mix, thickness=exact(thickness),
                   batch_remaining={pid: exact(new_remaining[pid]) for pid in pot_order},
                   residual=residual)
    s.record('unload_receipt', strip_id, 0, gate_id, receipt)

    unload_info = dict(id=gate_id, event_id=s.event_id, minute=s.minute,
                       temperature=temperature, mass=entry['mass'],
                       total_mass=entry['mass'], ticket=ticket_id, cell=cid,
                       generation=generation, blend=True, draws=draw_evidence,
                       batch_remaining=receipt['batch_remaining'])
    cell.update(state='awaiting-handover', unload=unload_info)
    strip.save(s, cell)

    for pid in pot_order:
        debit = debits[pid]
        if debit:
            batch = batches[pid]
            batch['remaining'] = exact(new_remaining[pid])
            s.put('mix_batch', pid, batch)
            s.postings(key('mix_batch', pid), f'blend:{gate_id}:{pid}', -debit,
                       new_remaining[pid], strip=strip_id, ticket=ticket_id,
                       cell=cid, generation=generation)

    entry['status'] = 'laid'
    entry['gate'] = gate_id
    entry['laid_minute'] = s.minute
    entry['actual'] = {pid: mass for pid, mass in draws}
    ticket['gates'].append(gate_id)
    ticket['state'] = 'completed' if all(item['status'] == 'laid' for item in ticket['cells']) else 'partly-laid'
    s.put('blend_ticket', ticket_id, ticket)

    return cell['rule'], [], receipt


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------

def snapshot(s, ticket_id):
    ticket = s.get('blend_ticket', ticket_id, ordered=False)
    ticket['pots_detail'] = []
    for pid in ticket['pots']:
        batch = s.get('mix_batch', pid, ordered=False)
        detail = dict(id=pid, state=batch['state'], remaining=batch['remaining'],
                      origin=batch.get('origin', 'plant'))
        if 'decision' in batch:
            detail['decision'] = dict(
                mass=batch['decision']['mass'], dry=batch['decision']['dry'],
                binder=batch['decision']['binder'],
                version=batch['decision'].get('version'),
                sieves=[dict(sieve=row['sieve'], passing=row['passing'])
                        for row in batch['decision'].get('sieves', [])])
        ticket['pots_detail'].append(detail)
    ticket['gate_history'] = [row for row in s.history('unload_receipt', ticket['strip'])
                              if row.get('ticket') == ticket_id]
    issue = s.receipt(ticket.get('issue_event')) if ticket.get('issue_event') else None
    ticket['issue_receipt'] = issue
    return ticket


COMMANDS = {
    'ticket': ticket,      # 签发合铺单（documented primary name）
    'open': ticket,         # house-style alias, parallel to strip.open/joint.open
    'issue': ticket,        # 签发 alias
    'unload': unload,       # 开闸实卸（parallel to strip.unload）
    'gate': unload,         # 开闸报送 alias
}
