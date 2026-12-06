"""Full-thickness single-cell milling handover: line approval, execution and re-opening.

A milling plan is filed before work starts.  It evaluates every field-allowed
north/south cut line against the damage rectangle and the joint sections
currently registered in :mod:`pave.joint`.  Execution splits the handed-over
cell into a repair block (new generation, goes through the normal strip
pipeline) and a retained block (kept material, original handover evidence),
retires every joint section on the demolition side and never revives retired
sections.
"""
from fractions import Fraction

from . import strip
from .store import (array, exact, fields, fraction, integer, key, name, require)

# The standing daily recommendation policy.  The crew only chooses a line; the
# ledger chooses the recommended one and documents the work handed forward.
POLICY = 'least-milling'
POLICY_TEXT = ('least-milling: among lines that fully cover the damage without '
               'splitting any existing section, choose the smallest milling area '
               '(then the smallest total sealed volume to tear out); a line short '
               'of the original right edge leaves a new in-cell edge that must be '
               'cut and sealed as a separate joint once the repair block is handed over')


# ---------------------------------------------------------------- geometry

def section_intervals(section, cells):
    """Restore section-relative spans to field coordinates on the source edge."""
    src = section['source']['edge_source']
    strip_id, cid, side = name(src['strip']), name(src['cell']), src['edge']
    rect = cells[cid]['rect']
    fixed_axis, fixed, edge_lo, edge_hi = strip.edge(rect, side)
    start, end = section['span']
    return fixed_axis, fixed, edge_lo + start, edge_lo + end, cid, side


def discover(s, strip_id, cell_id, rect):
    """All current joint sections physically touching the cell, geometry resolved."""
    x0, y0, x1, y1 = rect
    found = []
    for joint_state in s.all('joint'):
        for sid, generation in joint_state['sections'].items():
            section = s.get('joint_section', key(joint_state['id'], sid, generation),
                            ordered=False)
            if 'substrate' in joint_state['source']:
                continue  # independent substrate sections are outside this approval
            source = section['source']['edge_source']
            if name(source['strip']) != strip_id:
                continue  # this approval only settles sections on one strip
            fixed_axis, fixed, p0, p1, owner, side = section_intervals(
                section, s.cell_lookup[strip_id])
            touching = False
            if fixed_axis == 'y':
                # Horizontal edge (top/bottom): fixed is a y on a cell boundary,
                # the span runs in x. Boundary coordinates are inclusive.
                touching = y0 <= fixed <= y1 and strip.overlap((p0, p1), (x0, x1))
            else:
                # Vertical edge (left/right): fixed is an x on a boundary,
                # the span runs in y.
                touching = x0 <= fixed <= x1 and strip.overlap((p0, p1), (y0, y1))
            if touching:
                found.append(dict(joint=joint_state['id'], section=sid, generation=generation,
                                  state=section['state'], fixed_axis=fixed_axis, fixed=fixed,
                                  interval=[p0, p1], owner=owner, side=side,
                                  sealed_volume=(section.get('seal') or {}).get('volume', 0)))
    return found


def classify(entries, cut_x, rect):
    """Classify each touching section for a vertical cut line at ``cut_x``."""
    x0, _, x1, _ = rect
    full_cell = cut_x >= x1
    removed, kept, blockers = [], [], []
    for entry in entries:
        if entry['fixed_axis'] == 'y':
            # Horizontal-edge section: its east/west interval can be cut through.
            p0, p1 = entry['interval']
            if p1 <= cut_x:
                verdict = 'remove'
            elif p0 >= cut_x:
                verdict = 'keep'
            else:
                verdict = 'split'
        else:
            # Vertical-edge section: fixed in x; either wholly on one side or
            # removed together with a full-cell replacement.
            if full_cell or entry['fixed'] <= x0:
                verdict = 'remove'
            else:
                verdict = 'keep'
        item = dict(entry, verdict=verdict)
        if verdict == 'remove':
            removed.append(item)
        elif verdict == 'keep':
            kept.append(item)
        else:
            blockers.append(item)
    return removed, kept, blockers


def section_fingerprint(entries):
    return sorted([list((e['joint'], e['section'], e['generation'], e['state'],
                          e['sealed_volume'], e['fixed_axis'], e['fixed'],
                          e['interval'][0], e['interval'][1])) for e in entries])


# ---------------------------------------------------------------- approval

def assess(s, obj, d, g):
    fields(d, 'strip cell generation damage cuts')
    strip_id = name(d['strip'])
    cid = name(d['cell'])
    generation = integer(d['generation'], 1)
    listing = s.get('paving_strip', strip_id, ordered=False)['cells']
    require(cid in listing, 'MISSING_SOURCE')
    require(listing[cid] == generation, 'STALE_GENERATION')
    cell = strip.current(s, strip_id, cid, generation)
    require(cell['state'] == 'handed-over', 'CELL_NOT_HANDED_OVER')
    x0, y0, x1, y1 = cell['rect']

    damage = array(d['damage'], 4)
    dx0, dy0, dx1, dy1 = map(integer, damage)
    require(x0 <= dx0 < dx1 <= x1 and y0 <= dy0 < dy1 <= y1, 'DAMAGE_OUTSIDE_CELL')

    cut_values = array(d['cuts'])
    seen = set()
    for value in cut_values:
        cut_x = integer(value)
        require(x0 < cut_x <= x1, 'CUT_OUTSIDE_CELL')
        require(cut_x not in seen, 'DUPLICATE_CUT')
        seen.add(cut_x)

    s.cell_lookup = {strip_id: {c: strip.current(s, strip_id, c, gen)
                                for c, gen in listing.items()}}
    entries = discover(s, strip_id, cid, cell['rect'])
    lines = []
    for cut_x in sorted(seen):
        mill_rect = [x0, y0, cut_x, y1]
        # The cut runs full height, so only the damage's east edge matters.
        covers = dx1 <= cut_x
        removed, kept, blockers = classify(entries, cut_x, cell['rect'])
        sealed = sum(e['sealed_volume'] for e in removed)
        line = dict(cut=cut_x, full_cell=cut_x >= x1, mill_rect=mill_rect,
                    milling_area=(cut_x - x0) * (y1 - y0), damage_covered=covers,
                    blocked=[dict(joint=e['joint'], section=e['section'],
                                  generation=e['generation'], state=e['state'],
                                  interval=e['interval'], fixed=e['fixed'],
                                  fixed_axis=e['fixed_axis'])
                             for e in blockers],
                    removable=[dict(joint=e['joint'], section=e['section'],
                                    generation=e['generation'], state=e['state'],
                                    sealed_volume=e['sealed_volume'], owner=e['owner'],
                                    side=e['side']) for e in removed],
                    retained=[dict(joint=e['joint'], section=e['section'],
                                   generation=e['generation'], state=e['state'],
                                   sealed_volume=e['sealed_volume']) for e in kept],
                    removed_sealed_volume=sealed)
        line['eligible'] = covers and not blockers
        line['reject_reasons'] = ([] if line['eligible']
                                  else [*([] if covers else ['DAMAGE_NOT_COVERED']),
                                        *(['SECTION_SPLIT'] if blockers else [])])
        lines.append(line)

    eligible = [line for line in lines if line['eligible']]
    recommended = None
    if eligible:
        recommended = min(eligible, key=lambda line: (line['milling_area'],
                                                       line['removed_sealed_volume'], line['cut']))
        recommended = dict(cut=recommended['cut'], policy=POLICY, policy_text=POLICY_TEXT,
                           full_cell=recommended['full_cell'],
                           new_in_cell_edge=None if recommended['full_cell'] else recommended['cut'],
                           deferred_work=([] if recommended['full_cell'] else
                                          ['the new in-cell edge between repair and retained blocks '
                                           'cannot be cut until the repair block is handed over; it '
                                           'then needs a separate joint open/prepare/seal/finish job']))

    plan = dict(id=obj, strip=strip_id, cell=cid, generation=generation,
                rect=cell['rect'], damage=damage, state='filed',
                handover_event=cell['handover']['event_id'],
                section_fingerprint=section_fingerprint(entries),
                lines=lines, recommendation=recommended,
                created_event=s.event_id, created_minute=s.minute)
    s.put('milling_plan', obj, plan, new=True)
    return obj, [], plan


# ---------------------------------------------------------------- execution

def current_sections(s, refs):
    loaded = []
    for ref in refs:
        joint_id, sid, generation = ref['joint'], ref['section'], ref['generation']
        joint_state = s.get('joint', joint_id, ordered=False)
        require(joint_state['sections'].get(sid) == generation, 'PLAN_STALE')
        section = s.get('joint_section', key(joint_id, sid, generation), ordered=False)
        loaded.append((joint_state, section, ref))
    return loaded


def rebuild_neighbors(s, strip_id):
    cells = {cid: s.get('paving_cell', key(strip_id, cid, gen), ordered=False)
             for cid, gen in s.get('paving_strip', strip_id, ordered=False)['cells'].items()}
    for identity, cell in cells.items():
        neighbors = {}
        for side in strip.EDGES:
            axis, fixed, start, end = strip.edge(cell['rect'], side)
            adjacent = []
            for other_id, other in cells.items():
                other_axis, other_fixed, lo, hi = strip.edge(other['rect'], strip.OPPOSITE[side])
                if other_id != identity and (axis, fixed) == (other_axis, other_fixed) \
                        and strip.overlap((start, end), (lo, hi)):
                    adjacent.append(dict(cell=other_id, span=[max(start, lo), min(end, hi)]))
            neighbors[side] = adjacent
        cell['neighbors'] = neighbors
        cell['edges'] = {side: strip.edge(cell['rect'], side)[3] - strip.edge(cell['rect'], side)[2]
                         for side in strip.EDGES}
        s.put('paving_cell', key(strip_id, identity, cell['generation']), cell)


def retained_id(cid, generation):
    return f'{cid}#retained-{generation}'


def mill(s, obj, d, g):
    fields(d, 'plan cut removals')
    plan = s.get('milling_plan', name(d['plan']))
    require(plan['state'] == 'filed', 'PLAN_ALREADY_USED')
    strip_id, cid, generation = plan['strip'], plan['cell'], plan['generation']
    require(integer(g, 1) == generation, 'STALE_GENERATION')
    cut_x = integer(d['cut'])
    line = next((item for item in plan['lines'] if item['cut'] == cut_x), None)
    require(line is not None, 'CUT_NOT_APPROVED')
    require(line['eligible'], 'CUT_NOT_ELIGIBLE')

    listing = s.get('paving_strip', strip_id, ordered=False)['cells']
    require(listing[cid] == generation, 'STALE_GENERATION')
    cell = strip.current(s, strip_id, cid, generation)
    require(cell['state'] == 'handed-over', 'CELL_NOT_HANDED_OVER')

    # Re-derive the present situation: anything started, replaced or re-poured
    # after the approval invalidates the filed list.
    s.cell_lookup = {strip_id: {c: strip.current(s, strip_id, c, gen)
                                for c, gen in listing.items()}}
    present = discover(s, strip_id, cid, cell['rect'])
    require(section_fingerprint(present) == plan['section_fingerprint'], 'PLAN_STALE')
    removed_now, kept_now, blocked_now = classify(present, cut_x, cell['rect'])
    tokens = lambda entries: {(e['joint'], e['section'], e['generation']) for e in entries}
    require(tokens(removed_now) == {(r['joint'], r['section'], r['generation'])
                                    for r in line['removable']}, 'PLAN_STALE')
    require(tokens(kept_now) == {(r['joint'], r['section'], r['generation'])
                                 for r in line['retained']}, 'PLAN_STALE')
    require(tokens(blocked_now) == {(r['joint'], r['section'], r['generation'])
                                    for r in line['blocked']}, 'PLAN_STALE')
    require(not blocked_now, 'CUT_NOT_ELIGIBLE')

    requested = array(d['removals'])
    require(len(requested) == len(removed_now), 'REMOVAL_LIST_MISMATCH')
    expected = {(e['joint'], e['section'], e['generation']) for e in removed_now}
    actual = set()
    checks = {}
    for item in requested:
        fields(item, 'joint section generation removed_volume')
        token = (name(item['joint']), name(item['section']), integer(item['generation'], 1))
        require(token in expected and token not in actual, 'REMOVAL_LIST_MISMATCH')
        actual.add(token)
        checks[token] = integer(item['removed_volume'], 0)
    require(actual == expected, 'REMOVAL_LIST_MISMATCH')

    x0, y0, x1, y1 = cell['rect']
    total_area = cell['area']
    mill_area = line['milling_area']
    original_mass = Fraction(cell['unload']['mass'])
    waste_mass = original_mass * mill_area / total_area
    kept_mass = original_mass - waste_mass
    require(waste_mass + kept_mass == original_mass)

    # Retire every section on the demolition side in the same transaction.
    section_results = []
    for joint_state, section, ref in current_sections(s, removed_now):
        token = (joint_state['id'], section['id'], section['generation'])
        sealed = section.get('seal')
        sealed_volume = sealed['volume'] if sealed else 0
        require(checks[token] == sealed_volume, 'REMOVAL_VOLUME_MISMATCH')
        evidence = dict(event_id=s.event_id, minute=s.minute, plan=plan['id'], cut=cut_x,
                        generation=section['generation'], sealed=bool(sealed),
                        waste_volume=sealed_volume,
                        seal_event=sealed['event_id'] if sealed else None)
        section.update(state='removed', milling_removal=evidence)
        s.record('milling_removal', key(joint_state['id'], section['id']),
                 section['generation'], s.event_id, evidence)
        s.put('joint_section',
              key(joint_state['id'], section['id'], section['generation']), section)
        section_results.append(dict(joint=joint_state['id'], section=section['id'],
                                    generation=section['generation'],
                                    sealed_volume=sealed_volume, waste_volume=sealed_volume,
                                    state=section['state']))

    full_cell = line['full_cell']
    retained = None
    mill_rect = line['mill_rect']
    if not full_cell:
        # Retained block keeps the original material and handover basis.
        rid = retained_id(cid, generation)
        retained_rect = [cut_x, y0, x1, y1]
        retained_cell = dict(id=rid, strip=strip_id, rect=retained_rect,
                             area=(x1 - cut_x) * (y1 - y0), rule=cell['rule'],
                             generation=1, state='handed-over', effective_passes=0,
                             edges={}, neighbors={},
                             unload=dict(cell['unload'], mass=exact(kept_mass),
                                         retained=True, origin_cell=cid,
                                         origin_generation=generation, milling_plan=plan['id']),
                             handover=dict(cell['handover'], retained=True,
                                           origin_cell=cid, origin_generation=generation,
                                           origin_handover_event=cell['handover']['event_id'],
                                           retained_rect=retained_rect, milling_event=s.event_id,
                                           milling_plan=plan['id']))
        s.put('paving_cell', key(strip_id, rid, 1), retained_cell, new=True)
        s.record('handover', key(strip_id, rid), 1, s.event_id, retained_cell['handover'])
        listing[rid] = 1
        retained = dict(id=rid, rect=retained_rect, area=retained_cell['area'],
                        kept_mass=exact(kept_mass), origin_cell=cid,
                        origin_generation=generation)

        # Sections left in service on the retained side now point at it, while
        # the thermal calculation keeps the original reference length and seal.
        for joint_state, section, _ in current_sections(s, kept_now):
            basis = section['source'].get('milling_basis')
            anchor = section['source'].get('reference_cell')
            if anchor == cid or (basis and basis.get('cell') == cid):
                section['source']['milling_basis'] = dict(cell=rid, strip=strip_id,
                                                          origin_cell=cid,
                                                          origin_generation=generation,
                                                          plan=plan['id'], event_id=s.event_id)
                s.put('joint_section',
                      key(joint_state['id'], section['id'], section['generation']), section)

    # The repair block takes the next generation and re-enters the strip pipeline.
    next_generation = generation + 1
    repair_rect = [x0, y0, x1, y1] if full_cell else mill_rect
    repair = {k: cell[k] for k in ('id', 'strip', 'rule')}
    repair.update(rect=repair_rect, area=mill_area, generation=next_generation,
                  state='awaiting-unload', effective_passes=0, edges={}, neighbors={})
    s.put('paving_cell', key(strip_id, cid, next_generation), repair, new=True)

    old_evidence = dict(event_id=s.event_id, minute=s.minute, plan=plan['id'], cut=cut_x,
                        generation=generation, full_cell=full_cell, mill_rect=mill_rect,
                        milling_area=mill_area, retained_area=total_area - mill_area,
                        original_mass=exact(original_mass), waste_mass=exact(waste_mass),
                        kept_mass=exact(kept_mass),
                        removals=[dict(r, confirmed_volume=r['sealed_volume'])
                                  for r in section_results],
                        retained=retained, next_generation=next_generation)
    cell.update(state='milled', milling=old_evidence)
    strip.save(s, cell)
    listing[cid] = next_generation
    strip_state = s.get('paving_strip', strip_id, ordered=False)
    strip_state['cells'] = listing
    s.put('paving_strip', strip_id, strip_state)
    rebuild_neighbors(s, strip_id)

    plan.update(state='consumed', consumed_event=s.event_id, consumed_minute=s.minute,
                executed_cut=cut_x)
    s.put('milling_plan', plan['id'], plan)
    s.record('milling_receipt', key(strip_id, cid), generation, s.event_id, old_evidence)
    return obj, [], old_evidence


COMMANDS = {'assess': assess, 'mill': mill}
