"""Water-isolation handover orders over paving cells and completed joint sections.

The field is the rectangle named by the issuing clerk.  Cells of one strip must
tile that rectangle and every one of them must be handed over in its current
generation.  Water may pass between two cells only when their common edge has a
positive-length interval that is not covered by a completed joint section whose
handover receipts belong to both current cell generations.  Independent
substrates, outer edges and receipts from an older generation never fill an
interior gap.

Only the sections actually reviewed by the order are used when a later refit is
reported.  A paused order is never revived by a later measurement or by a new
generation; a fresh order is required.
"""
from itertools import combinations

from . import strip as paving
from .store import Rejection, integer, key, name, require


def _coerce_rect(value):
    require(type(value) is list and len(value) == 4)
    values = [integer(item) for item in value]
    require(values[0] < values[2] and values[1] < values[3])
    return values


def _cells(s, strip_id):
    index = s.get('paving_strip', strip_id, ordered=False)
    return {cid: s.get('paving_cell', key(strip_id, cid, generation), ordered=False)
            for cid, generation in index['cells'].items()}


def _intersection(a, b):
    return (max(a[0], b[0]) < min(a[2], b[2]) and
            max(a[1], b[1]) < min(a[3], b[3]))


def _field_rows(s, strip_id, rectangle):
    """Cells tiling the field, without requiring handover."""
    x0, y0, x1, y1 = rectangle
    rows = _cells(s, strip_id)
    selected = {}
    touched = {}
    for cid, cell in rows.items():
        if not _intersection(cell['rect'], rectangle):
            continue
        cx0, cy0, cx1, cy1 = cell['rect']
        touched[cid] = cell
        if x0 <= cx0 < cx1 <= x1 and y0 <= cy0 < cy1 <= y1:
            selected[cid] = cell
    for cid in touched:
        require(cid in selected, 'CELL_OUTSIDE_FIELD')
    require(selected, 'FIELD_NOT_COVERED')
    area = sum((cell['rect'][2] - cell['rect'][0]) * (cell['rect'][3] - cell['rect'][1])
               for cell in selected.values())
    require(area == (x1 - x0) * (y1 - y0), 'FIELD_NOT_COVERED')
    return selected


def field_cells(s, strip_id, rectangle):
    """Return the handed-over cells tiling the field, or reject with one reason."""
    selected = _field_rows(s, strip_id, rectangle)
    for cell in selected.values():
        require(cell['state'] == 'handed-over', 'CELL_NOT_HANDED_OVER')
    return selected


def _adjacencies(cells):
    edges = []
    identities = sorted(cells)
    for left in range(len(identities)):
        for right in range(left + 1, len(identities)):
            first, second = identities[left], identities[right]
            a, b = cells[first], cells[second]
            for side in paving.EDGES:
                axis, fixed, lo, hi = paving.edge(a['rect'], side)
                other_axis, other_fixed, other_lo, other_hi = paving.edge(
                    b['rect'], paving.OPPOSITE[side])
                if axis != other_axis or fixed != other_fixed:
                    continue
                start, end = max(lo, other_lo), min(hi, other_hi)
                if start >= end:
                    continue
                edges.append(dict(cells=[first, second], side=[side, paving.OPPOSITE[side]],
                                  axis=axis, fixed=fixed, span=[start, end]))
    edges.sort(key=_edge_order)
    return edges


def _edge_order(edge):
    return (edge['axis'], edge['fixed'], edge['cells'], edge['span'])


def _edge_key(edge):
    return (edge['axis'], edge['fixed'], tuple(edge['cells']), tuple(edge['span']))


def _segment_order(segment):
    return (segment['axis'], segment['fixed'], segment['span'], segment['joint'],
            segment['section'], segment['generation'])


def _section_segments(s, strip_id, cells, edges):
    """Read completed current-generation sections and align them to real edges."""
    segments = []
    for joint in s.all('joint'):
        joint_id = joint['id']
        for section_id, generation in joint['sections'].items():
            section = s.get('joint_section', key(joint_id, section_id, generation),
                            ordered=False)
            if section['state'] != 'complete':
                continue
            source = section.get('source', {})
            edge_source = source.get('edge_source')
            if not isinstance(edge_source, dict) or edge_source.get('strip') != strip_id:
                continue
            primary, side = edge_source.get('cell'), edge_source.get('edge')
            if primary not in cells or side not in paving.EDGES:
                continue
            _, _, offset, _ = paving.edge(cells[primary]['rect'], side)
            physical = [offset + section['span'][0], offset + section['span'][1]]
            matches = [edge for edge in edges
                       if (edge['cells'][0] == primary and edge['side'][0] == side) or
                       (edge['cells'][1] == primary and edge['side'][1] == side)]
            matches = [edge for edge in matches
                       if max(physical[0], edge['span'][0]) < min(physical[1], edge['span'][1])]
            if len(matches) != 1:
                continue
            edge = matches[0]
            if not (edge['span'][0] <= physical[0] and physical[1] <= edge['span'][1]):
                continue
            handovers = source.get('handovers', {})
            receipts = {}
            valid = True
            for cell_id in edge['cells']:
                handover = handovers.get(cell_id)
                if (handover is None or handover.get('generation') != cells[cell_id]['generation']
                        or cells[cell_id]['state'] != 'handed-over'):
                    valid = False
                    break
                receipts[cell_id] = dict(generation=handover['generation'],
                                         event_id=handover['event_id'])
            if not valid:
                continue
            segments.append(dict(joint=joint_id, section=section_id,
                                 generation=generation, span=list(physical),
                                 cells=list(edge['cells']), side=list(edge['side']),
                                 axis=edge['axis'], fixed=edge['fixed'],
                                 edge_span=list(edge['span']),
                                 finish=section['finish']['event_id'],
                                 handovers=receipts))
    segments.sort(key=_segment_order)
    return segments


def _covered(intervals, start, end):
    cursor = start
    for lo, hi in sorted(intervals):
        if lo > cursor:
            return False
        cursor = max(cursor, hi)
        if cursor >= end:
            return True
    return cursor >= end


def _blocked(edges, segments):
    """Edge keys whose whole common span is sealed by the chosen sections."""
    result = {}
    for edge in edges:
        intervals = [segment['span'] for segment in segments
                     if tuple(segment['cells']) == tuple(edge['cells'])]
        if intervals and _covered(intervals, edge['span'][0], edge['span'][1]):
            result[_edge_key(edge)] = intervals
    return result


def _route(cells, edges, blocked, start, end):
    """Shortest residual path in the cell graph, or None when isolated."""
    neighbours = {cid: [] for cid in cells}
    for edge in edges:
        if _edge_key(edge) in blocked:
            continue
        left, right = edge['cells']
        neighbours[left].append(right)
        neighbours[right].append(left)
    queue, previous = [start], {start: None}
    while queue:
        current = queue.pop(0)
        for other in neighbours[current]:
            if other not in previous:
                previous[other] = current
                if other == end:
                    path = [end]
                    while previous[path[-1]] is not None:
                        path.append(previous[path[-1]])
                    return list(reversed(path))
                queue.append(other)
    return None


def _evaluate(cells, edges, segments, water, protected):
    blocked = _blocked(edges, segments)
    return _route(cells, edges, blocked, water, protected), blocked


def _blocked_detail(edges, blocked):
    return [dict(cells=list(edge['cells']), sides=list(edge['side']), axis=edge['axis'],
                 fixed=edge['fixed'], span=list(edge['span']))
            for edge in edges if _edge_key(edge) in blocked]


def _barriers(cells, edges, segments, water, protected):
    """Independent barriers in a selection, and its number of blocked edges."""
    blocked = _blocked(edges, segments)
    independent = sum(1 for edge in edges if _edge_key(edge) in blocked
                      and _route(cells, edges, {_edge_key(edge)}, water, protected) is None)
    return independent, len(blocked)


def _select(cells, edges, segments, water, protected, limit):
    """Recommend the strongest isolation evidence the review quota can hold.

    Preferences, in order: more independent barriers (an order stays valid when
    one reviewed segment is refitted), more blocked edges and more reviewed
    length; finally the canonical segment order.  On a straight strip with a
    single cut through the boundary and a redundant pair on the next boundary,
    both barrier counts tie, and the redundant pair wins as the daily choice.
    The quota is never exceeded.
    """
    best = None
    best_score = best_order = None
    for size in range(limit + 1):
        for chosen in combinations(segments, size):
            if _evaluate(cells, edges, chosen, water, protected)[0] is not None:
                continue
            independent, blocked = _barriers(cells, edges, chosen, water, protected)
            length = sum(segment['span'][1] - segment['span'][0] for segment in chosen)
            score = (independent, blocked, length)
            order = tuple(_segment_order(segment) for segment in chosen)
            if (best_score is None or score > best_score
                    or (score == best_score and order < best_order)):
                best, best_score, best_order = chosen, score, order
    return best, best_score


def _minimum(cells, edges, segments, water, protected):
    for size in range(len(segments) + 1):
        for chosen in combinations(segments, size):
            if _evaluate(cells, edges, chosen, water, protected)[0] is None:
                return size
    return None


def _reviews(cells, edges, chosen, water, protected):
    reviewed = []
    for index, segment in enumerate(chosen):
        others = chosen[:index] + chosen[index + 1:]
        single = _evaluate(cells, edges, others, water, protected)[0] is None
        reviewed.append(dict(segment, single_exit=single))
    return reviewed


def _read_request(d):
    allowed = {'strip', 'rect', 'water_cell', 'water', 'protected_cell', 'protected',
               'max_sections', 'limit', 'review_limit'}
    require(type(d) is dict and set(d) <= allowed and {'strip', 'rect'} <= set(d))
    strip_id = name(d['strip'])
    rectangle = _coerce_rect(d['rect'])
    water = name(d.get('water_cell', d.get('water')))
    protected = name(d.get('protected_cell', d.get('protected')))
    require(water != protected, 'INVALID_CELL')
    limit = d.get('max_sections', d.get('limit', d.get('review_limit')))
    return strip_id, rectangle, water, protected, integer(limit, 0)


def issue(s, obj, d, g):
    """Issue an isolation handover order (``joint.isolate``)."""
    identity = name(obj)
    strip_id, rectangle, water, protected, limit = _read_request(d)
    cells = field_cells(s, strip_id, rectangle)
    require(water in cells and protected in cells, 'INVALID_CELL')
    edges = _adjacencies(cells)
    segments = _section_segments(s, strip_id, cells, edges)
    chosen, _ = _select(cells, edges, segments, water, protected, limit)
    if chosen is None:
        path, blocked = _evaluate(cells, edges, segments, water, protected)
        detail = dict(water_cell=water, protected_cell=protected, max_sections=limit,
                      available_sections=[dict(segment, single_exit=False)
                                          for segment in segments],
                      blocked_edges=_blocked_detail(edges, blocked))
        if path is None:
            detail['required_sections'] = _minimum(cells, edges, segments, water, protected)
            raise Rejection('REVIEW_LIMIT', detail=detail)
        detail['water_path'] = path
        detail['open_edges'] = [
            dict(cells=list(edge['cells']), sides=list(edge['side']), axis=edge['axis'],
                 fixed=edge['fixed'], span=list(edge['span']))
            for edge in edges if _edge_key(edge) not in blocked]
        raise Rejection('WATER_PATH', detail=detail)
    blocked = _blocked(edges, chosen)
    reviewed = _reviews(cells, edges, chosen, water, protected)
    independent, _ = _barriers(cells, edges, chosen, water, protected)
    detail = dict(water_cell=water, protected_cell=protected, max_sections=limit,
                  sections=reviewed, blocked_edges=_blocked_detail(edges, blocked),
                  barriers=independent, selected=len(chosen), available=len(segments))
    order = dict(id=identity, strip=strip_id, rect=rectangle, water_cell=water,
                 protected_cell=protected, max_sections=limit, state='active',
                 reviewed=reviewed, blocked_edges=detail['blocked_edges'],
                 issue=dict(detail, event_id=s.event_id, minute=s.minute))
    s.put('isolation_order', identity, order, new=True)
    s.record('isolation_review', key('isolation_order', identity), 0, s.event_id,
             dict(detail, event_id=s.event_id, minute=s.minute, decision='issued'))
    return identity, [], detail


def _live(s, order, segment):
    """Whether a reviewed segment still stands on current handover receipts."""
    index = s.get('paving_strip', order['strip'], ordered=False)
    joint = s.get('joint', segment['joint'], ordered=False)
    if joint['sections'].get(segment['section']) != segment['generation']:
        return False
    section = s.get('joint_section',
                    key(segment['joint'], segment['section'], segment['generation']),
                    ordered=False)
    if section['state'] != 'complete':
        return False
    handovers = section.get('source', {}).get('handovers', {})
    for cell_id, receipt in segment['handovers'].items():
        handover = handovers.get(cell_id)
        if handover is None or handover.get('generation') != receipt['generation']:
            return False
        current = index['cells'].get(cell_id)
        if current is None or current != receipt['generation']:
            return False
        cell = s.get('paving_cell', key(order['strip'], cell_id, current), ordered=False)
        if cell['state'] != 'handed-over':
            return False
    return True


def _settle(s, order, joint_id=None, strip_id=None):
    """Retain or pause an active order after one joint or strip changed."""
    cells = _field_rows(s, order['strip'], order['rect'])
    edges = _adjacencies(cells)
    kept = [segment for segment in order['reviewed'] if _live(s, order, segment)]
    removed = [segment for segment in order['reviewed']
               if not any(segment['joint'] == item['joint']
                          and segment['section'] == item['section']
                          and segment['generation'] == item['generation']
                          for item in kept)]
    if not removed:
        return
    path, blocked = _evaluate(cells, edges, kept, order['water_cell'], order['protected_cell'])
    detail = dict(event_id=s.event_id, minute=s.minute,
                  removed_sections=removed,
                  remaining_sections=kept if path is None else [],
                  blocked_edges=_blocked_detail(edges, blocked))
    if joint_id is not None:
        detail['joint'] = joint_id
    if strip_id is not None:
        detail['strip'] = strip_id
    if path is None:
        order.update(reviewed=kept, blocked_edges=detail['blocked_edges'])
        detail['decision'] = 'retained'
    else:
        order.update(state='paused', pause=dict(detail, decision='paused', water_path=path,
                                                reasons=['ISOLATION_LOST']))
        detail['decision'] = 'paused'
    s.put('isolation_order', order['id'], order)
    s.record('isolation_review', key('isolation_order', order['id']), 0, s.event_id, detail)


def refresh(s, joint_id=None, strip_id=None):
    """Re-check active orders after a field event; only ever retains or pauses."""
    for order in s.all('isolation_order'):
        if order['state'] != 'active':
            continue
        if joint_id is not None and not any(
                segment['joint'] == joint_id for segment in order['reviewed']):
            continue
        if strip_id is not None and order['strip'] != strip_id:
            continue
        _settle(s, order, joint_id, strip_id)


COMMANDS = {'isolate': issue}
