"""Read consistent snapshots with supporting historical receipts."""
import json
import uuid

from . import compaction, joint
from .store import dump, integer, key, require

# Lightweight refresh cursors.  A credential is an opaque token naming a row in
# ``refresh_credential``; the row keeps the submission sequence the holder has
# incorporated and the per-section fingerprints last delivered to that team.
# ``refresh_meta`` is a compact, JSON-free index of section rows (generation and
# preparation-expiry deadline) so a small refresh only touches sections that
# were actually written or are due for minute re-evaluation.
REFRESH_DDL = (
    '''CREATE TABLE IF NOT EXISTS refresh_credential (
           token TEXT PRIMARY KEY,
           joint TEXT NOT NULL,
           seen_seq INTEGER NOT NULL,
           eval_minute INTEGER NOT NULL,
           created_seq INTEGER NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS refresh_seen (
           token TEXT NOT NULL,
           cid TEXT NOT NULL,
           generation INTEGER NOT NULL,
           fingerprint TEXT NOT NULL,
           PRIMARY KEY (token, cid))''',
    '''CREATE TABLE IF NOT EXISTS refresh_meta (
           section_id TEXT PRIMARY KEY,
           joint TEXT NOT NULL,
           cid TEXT NOT NULL,
           generation INTEGER NOT NULL,
           event_seq INTEGER NOT NULL,
           deadline INTEGER)''',
    'CREATE INDEX IF NOT EXISTS idx_refresh_meta_due ON refresh_meta(joint, deadline)',
    'CREATE INDEX IF NOT EXISTS idx_refresh_meta_cid ON refresh_meta(joint, cid, generation)',
    'CREATE INDEX IF NOT EXISTS idx_joint_section_seq ON joint_section(event_seq)',
)


def ensure_refresh_tables(s):
    """One-time local preparation so credentials survive ledger reopen."""
    for statement in REFRESH_DDL:
        s.db.execute(statement)


def _max_event_seq(s):
    return int(s.db.execute('SELECT COALESCE(MAX(seq), 0) FROM events').fetchone()[0])


def _latest_event_minute(s):
    row = s.db.execute(
        "SELECT MAX(CAST(json_extract(payload, '$.minute') AS INTEGER)) FROM events").fetchone()
    return int(row[0] or 0)


def _like_prefix(jid, cid=None):
    """LIKE pattern matching ``key(jid, cid, generation)`` ids without decoding
    the whole joint catalog; LIKE metacharacters in names are escaped."""
    raw = dump([jid] if cid is None else [jid, cid])[:-1] + ','
    escaped = raw.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return escaped + '%'


def _rule_of(s, name, cache):
    if name not in cache:
        cache[name] = s.get('joint_rule', name, ordered=False)
    return cache[name]


def prep_deadline(section, rule):
    """Minute at which ``joint.prep_reasons`` first reports CLEANING_EXPIRED
    for the current preparation, or None when no cleaning deadline applies."""
    prep = section.get('preparation') or {}
    if 'cut' in section and not prep.get('wet') and 'clean' in prep:
        return prep['clean']['minute'] + rule['cleaning_life']
    return None


def light_section(s, jid, sid, minute, rules_cache=None):
    """The four fields the refresh list answers, projected at ``minute`` exactly
    like :func:`section` does for ``show joint`` -- but without reading any
    receipt history."""
    row = s.db.execute('SELECT data FROM joint_section WHERE id=?', (sid,)).fetchone()
    require(row is not None, 'MISSING_SOURCE')
    result = json.loads(row[0])
    rule = _rule_of(s, result['rule'], rules_cache if rules_cache is not None else {})
    record = {
        'id': result['id'],
        'generation': result['generation'],
        'rule': result['rule'],
        'state': result['state'],
        'blockers': [],
    }
    if result['state'] in ('awaiting-cut', 'cut', 'ready'):
        record['blockers'] = joint.prep_reasons(result, rule, minute)
        if record['state'] == 'ready' and record['blockers']:
            record['state'] = 'cut'
    return record


def _upsert_meta(s, sid, jid, cid, generation, event_seq, deadline):
    s.db.execute('''INSERT INTO refresh_meta(section_id, joint, cid, generation, event_seq, deadline)
                      VALUES (?,?,?,?,?,?)
                      ON CONFLICT(section_id) DO UPDATE SET
                          joint=excluded.joint, cid=excluded.cid, generation=excluded.generation,
                          event_seq=excluded.event_seq, deadline=excluded.deadline''',
                  (sid, jid, cid, generation, event_seq, deadline))


def _reconcile_meta_rows(s, jid, rows, cache):
    for sid, data, event_seq in rows:
        _, cid, generation = json.loads(sid)
        snapshot = json.loads(data)
        rule = _rule_of(s, snapshot['rule'], cache)
        _upsert_meta(s, sid, jid, cid, snapshot['generation'], event_seq,
                     prep_deadline(snapshot, rule))


def _current_section_id(s, jid, cid):
    row = s.db.execute('''SELECT section_id FROM refresh_meta
                          WHERE joint=? AND cid=? ORDER BY generation DESC LIMIT 1''',
                       (jid, cid)).fetchone()
    if row is not None:
        return row[0]
    rows = s.db.execute('SELECT id FROM joint_section WHERE id LIKE ? ESCAPE \'\\\'',
                        (_like_prefix(jid, cid),)).fetchall()
    require(rows, 'MISSING_SOURCE')
    return max(rows, key=lambda item: json.loads(item[0])[2])[0]


def refresh(s, jid=None, minute=None, credential=None):
    """Lightweight joint section refresh.

    With no ``credential`` this returns the whole section list projected at
    ``minute`` (default: the latest committed event minute) and a fresh opaque
    credential.  With a credential it returns only sections whose projected
    record differs from what that team last received, plus the same credential
    advanced to the new ledger watermark.  The credential lives in the ledger
    and stays usable after reopening; each token is an independent team cursor.

    The returned envelope states exactly which committed ledger prefix
    (``as_of_seq``) and evaluation minute (``minute``) the list was computed
    from.  Merging every ``sections`` payload into the previous list reproduces
    the lightweight fields of ``show joint`` at that same ledger state and
    minute.
    """
    ensure_refresh_tables(s)
    if minute is None:
        minute = _latest_event_minute(s)
    else:
        minute = integer(minute, 0)

    with s.db:
        s.db.execute('BEGIN IMMEDIATE')
        seq_now = _max_event_seq(s)

        if credential is None:
            require(jid is not None, 'MISSING_SOURCE')
            joint_state = s.get('joint', jid, ordered=False)
            catalog = joint_state['sections']
            # First list: reading the whole seam catalog and every section row is
            # the one full traversal the protocol allows.
            rows = s.db.execute(
                'SELECT id, data, event_seq FROM joint_section WHERE id LIKE ? ESCAPE \'\\\'',
                (_like_prefix(jid),)).fetchall()
            cache = {}
            _reconcile_meta_rows(s, jid, rows, cache)
            token = uuid.uuid4().hex
            s.db.execute('''INSERT INTO refresh_credential(token, joint, seen_seq, eval_minute, created_seq)
                            VALUES (?,?,?,?,?)''', (token, jid, seq_now, minute, seq_now))
            sections = {}
            seen_rows = []
            for cid, current in catalog.items():
                record = light_section(s, jid, key(jid, cid, current), minute, cache)
                sections[cid] = record
                seen_rows.append((token, cid, record['generation'], dump(record)))
            s.db.executemany('''INSERT INTO refresh_seen(token, cid, generation, fingerprint)
                                VALUES (?,?,?,?)''', seen_rows)
            return {
                'result': 'accepted', 'kind': 'joint_refresh', 'baseline': True,
                'joint': jid, 'minute': minute, 'as_of_seq': seq_now,
                'credential': token, 'sections': sections, 'changed': sorted(sections),
                'total': len(catalog),
            }

        cred_row = s.db.execute(
            'SELECT joint, seen_seq, eval_minute FROM refresh_credential WHERE token=?',
            (credential,)).fetchone()
        require(cred_row is not None, 'CREDENTIAL_NOT_FOUND')
        token_joint, seen_seq, last_minute = cred_row
        if jid is not None:
            require(jid == token_joint, 'CREDENTIAL_MISMATCH')
        jid = token_joint

        cache = {}
        candidate_cids = {}
        # 1) Committed writes after this credential's cursor.  Submission order
        #    (events.seq / row event_seq), never event minute, drives detection:
        #    legal back-filled work for another section may carry an earlier
        #    minute but a later sequence position.
        written = s.db.execute(
            '''SELECT id, event_seq FROM joint_section
               WHERE id LIKE ? ESCAPE '\\' AND event_seq > ? ORDER BY id''',
            (_like_prefix(jid), seen_seq)).fetchall()
        for sid, event_seq in written:
            _, cid, _generation = json.loads(sid)
            data = s.db.execute('SELECT data FROM joint_section WHERE id=?', (sid,)).fetchone()[0]
            snapshot = json.loads(data)
            rule = _rule_of(s, snapshot['rule'], cache)
            _upsert_meta(s, sid, jid, cid, snapshot['generation'], event_seq,
                         prep_deadline(snapshot, rule))
            candidate_cids[cid] = True
        # 2) Minute-driven re-evaluation through the compact deadline index.  The
        #    first band catches forward expiry at this minute; the second covers
        #    deadlines crossed back when a poll uses an earlier evaluation minute,
        #    so the merged list still equals show at the response's own minute.
        due = s.db.execute(
            '''SELECT DISTINCT cid FROM refresh_meta
               WHERE joint=? AND deadline IS NOT NULL
                 AND (deadline <= ?
                      OR (deadline > ? AND deadline <= ?))''',
            (jid, minute, minute, last_minute)).fetchall()
        for (cid,) in due:
            candidate_cids[cid] = True

        changed = {}
        for cid in sorted(candidate_cids):
            sid = _current_section_id(s, jid, cid)
            record = light_section(s, jid, sid, minute, cache)
            fingerprint = dump(record)
            seen = s.db.execute(
                'SELECT generation, fingerprint FROM refresh_seen WHERE token=? AND cid=?',
                (credential, cid)).fetchone()
            if seen is None or seen[1] != fingerprint:
                changed[cid] = record
                s.db.execute('''INSERT INTO refresh_seen(token, cid, generation, fingerprint)
                                VALUES (?,?,?,?)
                                ON CONFLICT(token, cid) DO UPDATE SET
                                    generation=excluded.generation, fingerprint=excluded.fingerprint''',
                              (credential, cid, record['generation'], fingerprint))

        s.db.execute('UPDATE refresh_credential SET seen_seq=?, eval_minute=? WHERE token=?',
                     (seq_now, minute, credential))
        total = s.db.execute(
            'SELECT COUNT(DISTINCT cid) FROM refresh_meta WHERE joint=?', (jid,)).fetchone()[0]
        return {
            'result': 'accepted', 'kind': 'joint_refresh', 'baseline': False,
            'joint': jid, 'minute': minute, 'as_of_seq': seq_now,
            'credential': credential, 'sections': changed, 'changed': sorted(changed),
            'total': total,
        }


# Descriptive alias for callers that prefer the domain name.
refresh_joint = refresh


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
