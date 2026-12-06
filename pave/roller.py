"""Offline roller shift planning, downtime handling and continuation.

A shift registers one roller at a starting work point, the integer travel
times between work points, the per-cell duration of one pass and the current
generations of the cells the crew owns. The planner turns the passes still
owed (derived from the original prediction threshold and the effective
passes already on the ledger) into an executable authorisation table.

The completion minute of every pass must land in the cell's original
compaction window; waiting at a work point until the hot bound has passed is
allowed. Travel and compaction exclusively occupy the roller, so a reported
downtime invalidates the remaining authorisations and continuation replans
from the cell where the roller actually stopped without touching the already
honoured prefix.
"""
from . import compaction, strip
from .store import Rejection, array, fields, integer, key, name, require

MAX_CELLS = 8
MAX_PASSES = 12
POLICIES = ('robust', 'earliest')


def owed_passes(cell, rule):
    """Passes still needed to reach the original prediction threshold."""
    if rule['initial'] >= rule['prediction_min']:
        return 0
    gap = rule['prediction_min'] - rule['initial']
    needed = -(-gap // rule['increment'])
    return max(0, needed - cell['effective_passes'])


def window_bounds(cell, rule):
    """Inclusive ``(earliest, latest)`` completion minutes of the original window.

    ``compaction.window`` follows the ledger's half-open convention, so the
    interval's end is the first minute that is already out of window.
    """
    span = compaction.window(cell, rule, cell['unload']['minute'])
    require(span['interval'], 'NO_ROLLER_WINDOW')
    return span['interval'][0], span['interval'][1] - 1


def feasible(now, point, order, travel, point_of, durations, bounds):
    """Replay a fixed cell order and check every completion minute is in-window."""
    for cid in order:
        arrival = now + travel[(point, point_of[cid])]
        start = max(arrival, bounds[cid][0] - durations[cid])
        end = start + durations[cid]
        if end > bounds[cid][1]:
            return False
        now, point = end, point_of[cid]
    return True


class EarliestSearch:
    """Depth-first search for the earliest finishing pass order.

    A branch is dominated when the same position and remaining count vector
    were already reached no later: any continuation feasible from the later
    arrival is also feasible from the earlier one, which can only finish
    sooner.
    """

    def __init__(self, travel, point_of, durations, bounds):
        self.travel = travel
        self.point_of = point_of
        self.durations = durations
        self.bounds = bounds
        self.best_order = None
        self.best_finish = None
        self.best_key = None
        self.visited = {}

    def run(self, now, point, counts):
        self.dfs(now, point, counts, [])
        return self.best_order, self.best_finish

    def step_end(self, now, point, cid):
        arrival = now + self.travel[(point, self.point_of[cid])]
        start = max(arrival, self.bounds[cid][0] - self.durations[cid])
        return start + self.durations[cid], arrival, start

    def dfs(self, now, point, counts, order):
        state = (point, counts)
        previous = self.visited.get(state)
        if previous is not None and previous <= now:
            return
        self.visited[state] = now
        if not any(counts):
            order_key = tuple(order)
            if self.best_finish is None or now < self.best_finish or (
                    now == self.best_finish and order_key < self.best_key):
                self.best_finish, self.best_order, self.best_key = now, list(order), order_key
            return
        if self.best_finish is not None and now >= self.best_finish:
            return
        for cid in sorted(i for i, remaining in enumerate(counts) if remaining):
            end, _, _ = self.step_end(now, point, cid)
            if end > self.bounds[cid][1] or (self.best_finish is not None and end >= self.best_finish):
                continue
            remaining = list(counts)
            remaining[cid] -= 1
            self.dfs(end, self.point_of[cid], tuple(remaining), order + [cid])


def materialize(now, point, order, travel, point_of, durations, bounds):
    authorizations = []
    for cid in order:
        arrival = now + travel[(point, point_of[cid])]
        start = max(arrival, bounds[cid][0] - durations[cid])
        end = start + durations[cid]
        authorizations.append(dict(cell=cid, start=start, end=end,
                                   arrival=arrival, waited=start - arrival))
        now, point = end, point_of[cid]
    return authorizations


def earliest_schedule(now, point, counts, travel, point_of, durations, bounds):
    order, finish = EarliestSearch(travel, point_of, durations, bounds).run(now, point, counts)
    if order is None:
        return None
    return materialize(now, point, order, travel, point_of, durations, bounds), finish


def can_finish(now, point, counts, travel, point_of, durations, bounds):
    """Memoised feasibility with the same dominance pruning as the search."""
    memo = {}

    def walk(now, point, counts):
        state = (point, counts)
        previous = memo.get(state)
        if previous is not None:
            if previous == -1:
                return True
            if previous <= now:
                return False
        memo[state] = now
        if not any(counts):
            memo[state] = -1
            return True
        for cid in sorted(i for i, remaining in enumerate(counts) if remaining):
            arrival = now + travel[(point, point_of[cid])]
            start = max(arrival, bounds[cid][0] - durations[cid])
            end = start + durations[cid]
            if end > bounds[cid][1]:
                continue
            remaining = list(counts)
            remaining[cid] -= 1
            if walk(end, point_of[cid], tuple(remaining)):
                memo[state] = -1
                return True
        return False

    return walk(now, point, counts)


def latest_start(point, counts, travel, point_of, durations, bounds):
    """Largest minute the roller may be ready at ``point`` and still finish.

    Feasibility versus start time is not monotone: waiting out a hot bound
    can make an early minute infeasible and a later one feasible again. The
    order tree (bounded by the eight-cell / twelve-pass limits) is therefore
    searched directly, memoising the latest acceptable ready minute per
    position and remaining count vector.
    """
    memo = {}

    def walk(point, counts):
        state = (point, counts)
        if state in memo:
            return memo[state]
        if not any(counts):
            memo[state] = 1 << 62
            return memo[state]
        best = None
        for cid in sorted(i for i, remaining in enumerate(counts) if remaining):
            lower, upper = bounds[cid]
            duration = durations[cid]
            leg = travel[(point, point_of[cid])]
            remaining = list(counts)
            remaining[cid] -= 1
            follow = walk(point_of[cid], tuple(remaining))
            if follow is None:
                continue
            # Latest completion that stays in-window and leaves the tail feasible.
            latest_end = min(upper, follow)
            # The pass can start at latest_end - duration, reached only after the leg.
            latest_ready = latest_end - duration - leg
            # And that completion must respect the hot bound as well.
            if latest_end < lower or latest_ready < 0:
                continue
            best = latest_ready if best is None else max(best, latest_ready)
        memo[state] = best
        return best

    return walk(point, counts)


def plan(now, point, counts, travel, point_of, durations, bounds, policy='robust'):
    """Build the shift table under the adopted issuing policy.

    ``earliest`` minimises the overall finish minute. ``robust`` takes that
    table as the baseline and only picks a different opening pass when it
    buys strictly more downtime tolerance after the first pass; the receipt
    always reports the predicted finish minute and the slack (the longest
    downtime starting right after the first pass that the table survives).
    """
    require(policy in POLICIES, 'INVALID_POLICY')
    full = tuple(counts)
    if not any(full):
        raise Rejection('NO_OWED_PASS')
    baseline = earliest_schedule(now, point, full, travel, point_of, durations, bounds)
    if baseline is None:
        return None
    base_table, base_finish = baseline

    def slack_of(table):
        first = table[0]['cell']
        remaining = list(full)
        remaining[first] -= 1
        if not any(remaining):
            return 0
        latest = latest_start(point_of[first], tuple(remaining), travel, point_of,
                              durations, bounds)
        return max(0, latest - table[0]['end']) if latest is not None else 0

    if policy == 'earliest':
        chosen = dict(table=base_table, finish=base_finish, slack=slack_of(base_table))
    else:
        base = dict(table=base_table, finish=base_finish, slack=slack_of(base_table),
                    first=base_table[0]['cell'])
        candidates = [base]
        for cid in sorted(i for i, remaining in enumerate(full) if remaining):
            arrival = now + travel[(point, point_of[cid])]
            start = max(arrival, bounds[cid][0] - durations[cid])
            end = start + durations[cid]
            if end > bounds[cid][1]:
                continue
            remaining = list(full)
            remaining[cid] -= 1
            head = [dict(cell=cid, start=start, end=end, arrival=arrival, waited=start - arrival)]
            if not any(remaining):
                table = head
            else:
                remainder = earliest_schedule(end, point_of[cid], tuple(remaining), travel,
                                              point_of, durations, bounds)
                if remainder is None:
                    continue
                table = head + remainder[0]
            candidates.append(dict(table=table, finish=table[-1]['end'],
                                   slack=slack_of(table), first=cid))
        # Only a strictly larger slack may override the earliest-finish baseline.
        best_slack = max(item['slack'] for item in candidates)
        if best_slack > base['slack']:
            chosen = sorted((item for item in candidates if item['slack'] == best_slack),
                            key=lambda item: (item['finish'], item['first']))[0]
        else:
            chosen = base
    table = chosen['table']
    return dict(authorizations=table, finish=table[-1]['end'], slack=chosen['slack'],
                first=table[0]['cell'], policy=policy)


def shift_key(identity):
    return key('roller_shift', identity)


def find_shift(s, strip_id, cid):
    for row in s.all('roller_shift'):
        if row['strip'] == strip_id and cid in row['cells'] and row['state'] in (
                'active', 'awaiting-continuation'):
            return row
    return None


def parse_travel(d, points):
    if 'travel' in d:
        grid = {}
        for entry in array(d['travel']):
            fields(entry, 'from to minutes')
            source, target = name(entry['from']), name(entry['to'])
            require(source in points and target in points, 'UNKNOWN_POINT')
            grid[(source, target)] = integer(entry['minutes'], 0)
        for source in points:
            for target in points:
                require((source, target) in grid, 'TRAVEL_MATRIX_INCOMPLETE')
        return grid
    coordinates = {}
    for item in array(d['points']):
        fields(item, 'id coordinate')
        identity = name(item['id'])
        require(identity in points, 'UNKNOWN_POINT')
        coordinates[identity] = integer(item['coordinate'])
    return {(a, b): abs(coordinates[a] - coordinates[b]) for a in points for b in points}


def build_context(s, strip_id, entries):
    cells, durations, bounds, counts = {}, {}, {}, []
    for entry in entries:
        fields(entry, 'cell generation point duration')
        cid = name(entry['cell'])
        require(cid not in cells, 'DUPLICATE_OBJECT')
        generation = integer(entry['generation'], 1)
        cell = strip.current(s, strip_id, cid, generation)
        require(cell['state'] == 'awaiting-handover' and 'unload' in cell, 'CELL_NOT_UNLOADED')
        rule = s.get('strip_rule', cell['rule'], ordered=False)
        owed = owed_passes(cell, rule)
        require(owed > 0, 'NO_OWED_PASS')
        cells[cid] = dict(id=cid, generation=generation, point=name(entry['point']), owed=owed,
                          rule=cell['rule'], window=list(window_bounds(cell, rule)))
        durations[cid] = integer(entry['duration'], 1)
        bounds[cid] = window_bounds(cell, rule)
        counts.append(owed)
    require(len(cells) <= MAX_CELLS, 'SHIFT_TOO_MANY_CELLS')
    require(sum(counts) <= MAX_PASSES, 'SHIFT_TOO_MANY_PASSES')
    return cells, durations, bounds, tuple(counts)


def open_shift(s, obj, d, g):
    fields(d, 'roller strip start start_minute cells', 'points travel policy')
    roller = name(d['roller'])
    strip_id = name(d['strip'])
    s.get('paving_strip', strip_id, ordered=False)
    start = name(d['start'])
    start_minute = integer(d['start_minute'], 0)
    entries = array(d['cells'])
    cells, durations, bounds, counts = build_context(s, strip_id, entries)
    points = {start} | {item['point'] for item in cells.values()}
    travel = parse_travel(d, points)
    require(travel[(start, start)] == 0, 'TRAVEL_MATRIX_INVALID')
    for row in s.all('roller_shift'):
        if row['state'] != 'active':
            continue
        require(row['roller'] != roller, 'SHIFT_ALREADY_OPEN')
        require(row['strip'] != strip_id, 'SHIFT_ALREADY_OPEN')
        require(not (set(row['cells']) & set(cells)), 'CELL_ALREADY_SCHEDULED')
    ordered = sorted(cells)
    index_of = {cid: i for i, cid in enumerate(ordered)}
    ordered_counts = tuple(counts[index_of[cid]] for cid in ordered)
    point_by_index = {index_of[cid]: cells[cid]['point'] for cid in ordered}
    point_by_cell = {cid: cells[cid]['point'] for cid in ordered}
    policy = d.get('policy', 'robust')
    result = plan(start_minute, start, ordered_counts, travel, point_by_index,
                  {index_of[cid]: durations[cid] for cid in ordered},
                  {index_of[cid]: bounds[cid] for cid in ordered}, policy)
    if result is None:
        raise Rejection('WINDOW_MISSED',
                        detail=dict(losses=[dict(cell=cid, window=list(bounds[cid]))
                                            for cid in ordered]))
    authorizations = [dict(seq=i, cell=ordered[step['cell']],
                           generation=cells[ordered[step['cell']]]['generation'],
                           point=point_by_index[step['cell']], start=step['start'], end=step['end'],
                           arrival=step['arrival'], waited=step['waited'], state='open',
                           event_id=None)
                      for i, step in enumerate(result['authorizations'])]
    shift = dict(id=obj, roller=roller, strip=strip_id, start=start, start_minute=start_minute,
                 minute=start_minute, state='active', policy=policy,
                 cells={cid: cells[cid]['generation'] for cid in ordered},
                 points=sorted(points),
                 travel=[dict(**{'from': a, 'to': b, 'minutes': travel[(a, b)]})
                         for a in sorted(points) for b in sorted(points)],
                 durations={cid: durations[cid] for cid in ordered},
                 point_of=point_by_cell, version=1, position=start,
                 done=[], downtimes=[], authorizations=authorizations)
    plan_receipt = dict(id=obj, version=1, event_id=s.event_id, minute=s.minute,
                        policy=policy, first=ordered[result['first']], finish=result['finish'],
                        slack=result['slack'], start=start, start_minute=start_minute,
                        authorizations=authorizations)
    s.put('roller_shift', shift_key(obj), shift, new=True)
    s.record('roller_plan', shift_key(obj), 1, s.event_id, plan_receipt)
    return obj, [], plan_receipt


def current_shift(s, obj):
    shift = s.get('roller_shift', shift_key(obj), ordered=False)
    require(shift['state'] in ('active', 'awaiting-continuation'), 'SHIFT_NOT_ACTIVE')
    return shift


def save_shift(s, shift):
    s.put('roller_shift', shift_key(shift['id']), shift)


def downtime(s, obj, d, g):
    fields(d, 'id start minutes')
    shift = current_shift(s, obj)
    identity = name(d['id'])
    start = integer(d['start'], 0)
    minutes = integer(d['minutes'], 1)
    require(shift['done'], 'DOWNTIME_BEFORE_FIRST_PASS')
    last = shift['authorizations'][shift['done'][-1]]
    require(start == last['end'], 'DOWNTIME_POSITION')
    for event in shift['downtimes']:
        require(not (start < event['end'] and event['start'] < start + minutes), 'DOWNTIME_OVERLAP')
    evidence = dict(id=identity, event_id=s.event_id, minute=s.minute, start=start,
                    minutes=minutes, end=start + minutes, version=shift['version'])
    shift['downtimes'].append(evidence)
    for seq, auth in enumerate(shift['authorizations']):
        if seq not in shift['done']:
            auth['state'] = 'invalidated'
    shift['state'] = 'awaiting-continuation'
    s.record('roller_downtime', shift_key(obj), shift['version'], identity, evidence)
    save_shift(s, shift)
    return obj, [], evidence


def remaining_counts(shift):
    counts = {cid: 0 for cid in shift['cells']}
    for seq, auth in enumerate(shift['authorizations']):
        if seq not in shift['done']:
            counts[auth['cell']] += 1
    return counts


def continue_shift(s, obj, d, g):
    fields(d, '', 'policy')
    shift = current_shift(s, obj)
    require(shift['state'] == 'awaiting-continuation', 'CONTINUATION_NOT_DUE')
    last_auth = shift['authorizations'][shift['done'][-1]]
    resume_minute = shift['downtimes'][-1]['end']
    point = last_auth['point']
    strip_id = shift['strip']
    travel = {(row['from'], row['to']): row['minutes'] for row in shift['travel']}
    counts_map = remaining_counts(shift)
    ordered = sorted(cid for cid, n in counts_map.items() if n)
    require(ordered, 'NOTHING_TO_CONTINUE')
    bounds, durations, fresh_owed = {}, {}, {}
    for cid in ordered:
        cell = strip.current(s, strip_id, cid, shift['cells'][cid])
        rule = s.get('strip_rule', cell['rule'], ordered=False)
        bounds[cid] = window_bounds(cell, rule)
        durations[cid] = shift['durations'][cid]
        fresh_owed[cid] = owed_passes(cell, rule)
    for cid in ordered:
        require(fresh_owed[cid] >= counts_map[cid], 'PASS_COUNT_CHANGED')
    policy = d.get('policy', shift['policy'])
    result = plan(resume_minute, point, tuple(counts_map[cid] for cid in ordered), travel,
                  {i: shift['point_of'][cid] for i, cid in enumerate(ordered)},
                  {i: durations[cid] for i, cid in enumerate(ordered)},
                  {i: bounds[cid] for i, cid in enumerate(ordered)}, policy)
    if result is None:
        missed = [dict(cell=cid, window=list(bounds[cid]), reason='WINDOW_MISSED') for cid in ordered]
        # The rejection rolls entity mutations back, so the loss is carried in
        # the persisted rejection receipt and surfaced by the shift query.
        raise Rejection('WINDOW_MISSED', detail=dict(losses=missed))
    new_version = shift['version'] + 1
    authorizations = [dict(seq=i, cell=ordered[step['cell']],
                           generation=shift['cells'][ordered[step['cell']]],
                           point=shift['point_of'][ordered[step['cell']]],
                           start=step['start'], end=step['end'], arrival=step['arrival'],
                           waited=step['waited'], state='open', event_id=None)
                      for i, step in enumerate(result['authorizations'])]
    shift['authorizations'] = [shift['authorizations'][i] for i in shift['done']] + authorizations
    shift['version'] = new_version
    shift['state'] = 'active'
    shift['position'] = point
    plan_receipt = dict(id=obj, version=new_version, event_id=s.event_id, minute=s.minute,
                        policy=policy, first=ordered[result['first']], finish=result['finish'],
                        slack=result['slack'], resumed_at=resume_minute, resumed_from=point,
                        authorizations=authorizations)
    save_shift(s, shift)
    s.record('roller_plan', shift_key(obj), new_version, s.event_id, plan_receipt)
    return obj, [], plan_receipt


def scheduled(s, strip_id, cid, generation, d, minute):
    """Validate a schedule-managed compaction report against the table."""
    fields(d, 'shift version start end', optional='cell id')
    shift = s.get('roller_shift', shift_key(name(d['shift'])), ordered=False)
    require(shift['strip'] == strip_id and cid in shift['cells']
            and shift['state'] == 'active', 'SHIFT_NOT_ACTIVE')
    require(integer(d['version'], 1) == shift['version'], 'STALE_PLAN_VERSION')
    require(generation == shift['cells'][cid], 'STALE_GENERATION')
    start, end = integer(d['start'], 0), integer(d['end'], 0)
    require(end == minute and 0 <= start < end, 'INVALID_PASS_MINUTES')
    seq = len(shift['done'])
    require(seq < len(shift['authorizations']), 'SHIFT_FULLY_DONE')
    auth = shift['authorizations'][seq]
    require(auth['state'] == 'open', 'AUTHORISATION_CONSUMED')
    require(auth['cell'] == cid and auth['start'] == start and auth['end'] == end,
            'PASS_NOT_AUTHORISED')
    travel = {(row['from'], row['to']): row['minutes'] for row in shift['travel']}
    if shift['done']:
        previous = shift['authorizations'][shift['done'][-1]]
        origin, last_end = previous['point'], previous['end']
    else:
        origin, last_end = shift['start'], shift['start_minute']
    require(start >= last_end + travel[(origin, auth['point'])], 'TRAVEL_TOO_SHORT')
    for event in shift['downtimes']:
        require(not (start < event['end'] and event['start'] < end), 'ROLLER_OCCUPIED')
    return shift, auth


def mark_done(s, shift, auth):
    seq = next(i for i, item in enumerate(shift['authorizations']) if item is auth)
    auth['state'] = 'done'
    auth['event_id'] = s.event_id
    shift['done'].append(seq)
    shift['position'] = auth['point']
    if len(shift['done']) == len(shift['authorizations']):
        shift['state'] = 'completed'
    save_shift(s, shift)


COMMANDS = {'open-shift': open_shift, 'downtime': downtime, 'continue': continue_shift}
