"""Transactional entity snapshots and immutable event/evidence ledgers."""
import json
import sqlite3
import re
from fractions import Fraction

ENTITIES = ('aggregate_bin binder_lot recipe_version grading_version mix_batch '
            'paving_strip paving_cell strip_rule joint joint_section joint_rule '
            'sealant_spec sealant_batch substrate roller_shift').split()
EVIDENCE = ('actual_charge inventory_movement batch_decision unload_receipt roller_pass '
            'core_sample handover cut_receipt preparation_event seal_event cure_interval '
            'thermal_observation removal_receipt finish_decision roller_plan '
            'roller_downtime').split()
RATIONAL = {'binder_ratio', 'mass_range', 'evaporation', 'density', 'alpha',
            'strain', 'thickness', 'cooling', 'heat_capacity'}


class Rejection(Exception):
    def __init__(self, *codes, detail=None):
        self.codes = codes
        self.detail = detail


def require(condition, code='INVALID_INPUT'):
    if not condition:
        raise Rejection(code)


def fields(value, required='', optional=''):
    needed = set(required.split())
    require(type(value) is dict and needed <= value.keys() <= needed | set(optional.split()))
    return value


def integer(value, minimum=None, maximum=None):
    require(type(value) is int and (minimum is None or value >= minimum)
            and (maximum is None or value <= maximum))
    return value


def name(value):
    require(type(value) is str and bool(value.strip()) and '\x00' not in value)
    return value


def array(value, size=None):
    require(type(value) is list and (len(value) == size if size is not None else bool(value)))
    return value


def rational(value, minimum=None):
    require(type(value) is int or isinstance(value, Fraction) or
            (type(value) is str and re.fullmatch(r'[+-]?[0-9]+/[0-9]+', value)))
    try:
        result = Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise Rejection('INVALID_INPUT') from error
    require(minimum is None or result >= minimum)
    return result


def interval(value, parse=integer):
    lo, hi = map(parse, array(value, 2))
    require(lo <= hi)
    return [lo, hi]


def inside(value, bounds):
    return bounds[0] <= value <= bounds[1]


def exact(value):
    value = Fraction(value)
    scaled = abs(value) * 100
    rounded = (2 * scaled.numerator + scaled.denominator) // (2 * scaled.denominator)
    sign = '-' if value < 0 else ''
    return {'numerator': value.numerator, 'denominator': value.denominator,
            'display': f'{sign}{rounded // 100}.{rounded % 100:02d}'}


def fraction(value):
    return Fraction(value['numerator'], value['denominator'])


def dump(value):
    def encode(value):
        if isinstance(value, Fraction):
            return exact(value)
        raise TypeError(f'Unsupported ledger value: {type(value).__name__}')

    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      default=encode, allow_nan=False)


def normalize(value, rational_context=False):
    if type(value) is dict:
        return {key: normalize(item, rational_context or key in RATIONAL)
                for key, item in value.items()}
    if type(value) is list:
        return [normalize(item, rational_context) for item in value]
    if rational_context:
        number = rational(value)
        return number.numerator if number.denominator == 1 else str(number)
    require(type(value) in (int, str, bool, type(None)))
    return value


def key(*parts):
    return dump(parts)


def scope(data):
    if isinstance(data, dict):
        if 'cell' in data or 'section' in data:
            return (data.get('cell'), data.get('section'))
        allocations = data.get('allocations')
        if isinstance(allocations, list) and all(isinstance(item, dict) for item in allocations):
            return sorted(dump([item.get('cell'), item.get('generation')]) for item in allocations)
    return None


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.execute('PRAGMA foreign_keys=ON')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def initialize(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY CHECK(version=1))')
            self.db.execute('INSERT OR IGNORE INTO schema_version VALUES (1)')
            self.db.execute('''CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL, receipt TEXT)''')
            for table in ENTITIES:
                self.db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                    id TEXT PRIMARY KEY, minute INTEGER NOT NULL, data TEXT NOT NULL,
                    event_seq INTEGER NOT NULL REFERENCES events(seq))''')
            for table in EVIDENCE:
                self.db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                    owner TEXT NOT NULL, generation INTEGER NOT NULL, id TEXT NOT NULL,
                    data TEXT NOT NULL, event_seq INTEGER NOT NULL REFERENCES events(seq),
                    PRIMARY KEY(owner,generation,id))''')

    def get(self, table, identity, *, ordered=True):
        row = self.db.execute(f'SELECT minute,data FROM {table} WHERE id=?', (identity,)).fetchone()
        require(row is not None, 'MISSING_SOURCE')
        if ordered:
            require(self.minute >= row[0], 'OUT_OF_ORDER')
        return json.loads(row[1])

    def all(self, table):
        return [json.loads(row[0]) for row in self.db.execute(f'SELECT data FROM {table} ORDER BY rowid')]

    def put(self, table, identity, value, *, new=False):
        if new:
            self.unique(table, identity)
            self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?)',
                            (identity, self.minute, dump(value), self.seq))
        else:
            self.db.execute(f'UPDATE {table} SET minute=?,data=?,event_seq=? WHERE id=?',
                            (self.minute, dump(value), self.seq, identity))

    def unique(self, table, identity):
        require(self.db.execute(f'SELECT 1 FROM {table} WHERE id=?', (identity,)).fetchone()
                is None, 'DUPLICATE_OBJECT')

    def record(self, table, owner, generation, identity, value):
        require(self.db.execute(f'SELECT 1 FROM {table} WHERE owner=? AND generation=? AND id=?',
                                (owner, generation, identity)).fetchone() is None, 'DUPLICATE_RECEIPT')
        self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?)',
                        (owner, generation, identity, dump(value), self.seq))

    def history(self, table, owner, generation=None):
        sql = f'SELECT data FROM {table} WHERE owner=?'
        params = [owner]
        if generation is not None:
            sql += ' AND generation=?'
            params.append(generation)
        return [json.loads(row[0]) for row in self.db.execute(sql + ' ORDER BY event_seq', params)]

    def receipt(self, event_id):
        row = self.db.execute('SELECT receipt FROM events WHERE event_id=?', (event_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def receipts(self, kind, obj=None):
        sql = "SELECT receipt FROM events WHERE json_extract(payload, '$.type') = ?"
        params = [kind]
        if obj is not None:
            sql += " AND json_extract(payload, '$.object') = ?"
            params.append(obj)
        sql += ' ORDER BY seq'
        return [json.loads(row[0]) for row in self.db.execute(sql, params)]

    def decisions(self, kind, obj, child_field, child, generation):
        rows = self.db.execute("""SELECT payload, receipt FROM events
            WHERE json_extract(payload, '$.type') = ? AND json_extract(payload, '$.object') = ?
            ORDER BY seq""", (kind, obj))
        results = []
        for payload, receipt in rows:
            event = json.loads(payload)
            data = event['data']
            if isinstance(data, dict) and data.get(child_field) == child and event.get('generation') == generation:
                results.append(dict(json.loads(receipt), minute=event['minute']))
        return results

    def postings(self, source, identity, change, remaining, **link):
        self.record('inventory_movement', source, 0, key(self.event_id, identity),
                    dict(event_id=self.event_id, minute=self.minute, change=Fraction(change),
                         remaining=Fraction(remaining), **link))

    def apply(self, kind, event, handler):
        fields(event, 'event_id object minute data', 'generation retry_of type')
        self.event_id = name(event['event_id'])
        self.minute = integer(event['minute'], 0, (1 << 63) - 1)
        obj = name(event['object'])
        if 'generation' in event:
            integer(event['generation'], 1)
        require(event.get('type', kind) == kind)
        normalized = dict(event, type=kind, data=normalize(event['data']))
        payload = dump(normalized)
        result = dict(result='accepted', event_id=self.event_id, object=obj, version=None,
                      reasons=[], type=kind)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing = self.db.execute('SELECT payload,receipt FROM events WHERE event_id=?',
                                       (self.event_id,)).fetchone()
            if existing:
                if existing[0] == payload:
                    return json.loads(existing[1])
                return dict(result, result='rejected', reasons=['EVENT_CONFLICT'])
            self.seq = self.db.execute('INSERT INTO events(event_id,payload) VALUES (?,?)',
                                       (self.event_id, payload)).lastrowid
            self.db.execute('SAVEPOINT business')
            try:
                if 'retry_of' in event:
                    reference = name(event['retry_of'])
                    prior = self.receipt(reference)
                    require(prior and prior['result'] == 'rejected' and prior['object'] == obj
                            and prior['type'] == kind and prior.get('generation') == event.get('generation'),
                            'INVALID_RETRY')
                    old_payload = self.db.execute('SELECT payload FROM events WHERE event_id=?',
                                                  (reference,)).fetchone()[0]
                    require(scope(json.loads(old_payload)['data']) == scope(event['data']), 'INVALID_RETRY')
                version, reasons, detail = handler(self, obj, normalized['data'], event.get('generation'))
                result.update(version=version, reasons=reasons, detail=detail)
                if reasons:
                    result['result'] = 'accepted_nonconforming'
            except Rejection as error:
                self.db.execute('ROLLBACK TO business')
                result.update(result='rejected', reasons=list(error.codes), detail=error.detail)
                if isinstance(error.detail, dict):
                    result['version'] = error.detail.get('version')
            if 'generation' in event:
                result['generation'] = event['generation']
            self.db.execute('RELEASE business')
            self.db.execute('UPDATE events SET receipt=? WHERE seq=?', (dump(result), self.seq))
            return json.loads(dump(result))
