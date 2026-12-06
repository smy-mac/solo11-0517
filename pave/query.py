"""Read consistent snapshots with supporting historical receipts."""
from . import compaction, joint, roller
from .store import key, require


def shift(s, identity):
    result = s.get('roller_shift', roller.shift_key(identity), ordered=False)
    result['plan_history'] = s.history('roller_plan', roller.shift_key(identity))
    result['downtime_history'] = s.history('roller_downtime', roller.shift_key(identity))
    result['plan_receipts'] = s.receipts('roller.open-shift', identity) + [
        receipt for receipt in s.receipts('roller.continue', identity)
        if receipt['result'] != 'rejected']
    result['continuation_rejections'] = [
        receipt for receipt in s.receipts('roller.continue', identity)
        if receipt['result'] == 'rejected']
    # A rejected continuation is persisted as an event receipt even though its
    # entity mutations rolled back; derive the terminal failure state from it.
    if result['state'] == 'awaiting-continuation' and result['continuation_rejections']:
        result['state'] = 'failed'
        result['losses'] = [receipt['detail'] for receipt in result['continuation_rejections']
                            if isinstance(receipt.get('detail'), dict)]
    done = set(result['done'])
    result['completed_passes'] = [auth for seq, auth in enumerate(result['authorizations'])
                                  if seq in done]
    result['open_passes'] = [auth for seq, auth in enumerate(result['authorizations'])
                             if seq not in done and auth['state'] == 'open']
    result['done_count'] = {cid: 0 for cid in result['cells']}
    for auth in result['completed_passes']:
        result['done_count'][auth['cell']] += 1
    return result



def cell(s, strip, cid, generation, minute):
    owner = key(strip, cid)
    result = s.get('paving_cell', key(strip, cid, generation), ordered=False)
    for table in ('roller_pass', 'core_sample', 'handover', 'removal_receipt'):
        result[table + '_history'] = s.history(table, owner, generation)
    rule = s.get('strip_rule', result['rule'], ordered=False)
    result['rules'] = rule
    result['decisions'] = s.decisions('strip.handover', strip, 'cell', cid, generation)
    if 'unload' in result:
        evaluated = max(result['unload']['minute'], minute)
        result['assessment'] = compaction.decision(result, rule, evaluated, result['core_sample_history'])
        result['roller_window'] = compaction.window(result, rule, minute)
    else:
        result['blockers'] = ['UNLOAD_MISSING']
    return result


def section(s, jid, cid, generation, minute):
    result = s.get('joint_section', key(jid, cid, generation), ordered=False)
    for table in ('cut_receipt', 'preparation_event', 'seal_event', 'cure_interval',
                  'thermal_observation', 'removal_receipt', 'finish_decision'):
        result[table + '_history'] = s.history(table, key(jid, cid), generation)
    rule = s.get('joint_rule', result['rule'], ordered=False)
    result['rules'] = rule
    result['decisions'] = {op: s.decisions('joint.' + op, jid, 'section', cid, generation)
                           for op in ('seal', 'finish')}
    result['placed_volume'] = result.get('seal', {}).get('volume', 0)
    result['waste_volume'] = result.get('removal', {}).get('waste_volume', 0)
    result['cure_remaining'] = max(0, rule['cure_minutes'] - result['cured'])
    if result['state'] in ('awaiting-cut', 'cut', 'ready'):
        result['blockers'] = joint.prep_reasons(result, rule, minute)
        if result['state'] == 'ready' and result['blockers']:
            result['state'] = 'cut'
    return result


def show(s, kind, identity, sub=None, generation=None, minute=None):
    with s.db:
        s.db.execute('BEGIN')
        return snapshot(s, kind, identity, sub, generation, minute)


def snapshot(s, kind, identity, sub, generation, minute):
    if kind == 'event':
        receipt = s.receipt(identity)
        require(receipt is not None, 'EVENT_NOT_FOUND')
        return receipt
    if kind == 'shift':
        return shift(s, identity)
    if kind in ('batch', 'aggregate', 'binder', 'sealant'):
        table = {'batch': 'mix_batch', 'aggregate': 'aggregate_bin', 'binder': 'binder_lot',
                 'sealant': 'sealant_batch'}[kind]
        state = s.get(table, identity, ordered=False)
        state['inventory'] = s.history('inventory_movement', key(table, identity))
        if kind == 'batch':
            state['charges'] = s.history('actual_charge', identity)
            state['decisions'] = s.history('batch_decision', identity)
            if 'recipe' in state:
                state['rules'] = s.get('recipe_version', state['recipe'], ordered=False)
        return state
    paving = kind in ('strip', 'cell')
    table, child_table, listing = ('paving_strip', 'paving_cell', 'cells') if paving else ('joint', 'joint_section', 'sections')
    state = s.get(table, identity, ordered=False)
    if sub is not None:
        require(sub in state[listing], 'MISSING_SOURCE')
    children = {}
    for cid, current in state[listing].items():
        if sub is not None and cid != sub:
            continue
        selected = generation if generation is not None else current
        row = s.db.execute(f'SELECT minute FROM {child_table} WHERE id=?',
                           (key(identity, cid, selected),)).fetchone()
        require(row is not None, 'MISSING_SOURCE')
        detail = (cell if paving else section)(s, identity, cid, selected, row[0] if minute is None else minute)
        detail['generations'] = list(range(1, current + 1))
        detail['current_generation'] = current
        children[cid] = detail
    if sub is not None:
        return children[sub]
    state[listing] = children
    if paving:
        state['handed_over'] = [cid for cid, item in children.items() if item['state'] == 'handed-over']
        state['unhanded'] = {cid: item['rect'] for cid, item in children.items() if item['state'] != 'handed-over'}
        state['unloads'] = s.history('unload_receipt', identity)
    return state
