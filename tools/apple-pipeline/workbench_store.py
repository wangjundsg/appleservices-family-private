"""Private workbench ledger. Each operation owns its SQLite connection/transaction.

The legacy executors keep their protocol files; this ledger owns scheduling and
resource ownership. No network or executor side effects occur in this module.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid


STATES = ('queued', 'running', 'succeeded', 'failed', 'needs_review', 'stopped', 'waiting')
KINDS = ('create', 'activate', 'verify', 'family', 'proxy_check')
# Supplier USD quotes have fractional cents. Store USD millionths, VND dong.
CURRENCY_SCALE = {'USD': 1000000, 'VND': 1}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def identifier(prefix):
    return prefix + '-' + uuid.uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS configuration (
 version INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
 id TEXT PRIMARY KEY, email TEXT NOT NULL COLLATE NOCASE UNIQUE, password TEXT NOT NULL,
 region TEXT NOT NULL, created_at REAL NOT NULL, device_dir TEXT NOT NULL UNIQUE,
 metadata TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS batches (
 id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('create','activate','verify','family','proxy_check')),
 snapshot TEXT NOT NULL, created_at REAL NOT NULL, stopped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id), ordinal INTEGER NOT NULL,
 account_id TEXT REFERENCES accounts(id), executor_id TEXT UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','needs_review','stopped','waiting')),
 stage TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
 retryable INTEGER NOT NULL DEFAULT 0, retry_of TEXT REFERENCES tasks(id),
 created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(batch_id,ordinal));
CREATE UNIQUE INDEX IF NOT EXISTS one_running_task ON tasks((1)) WHERE state='running';
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), ordinal INTEGER NOT NULL,
 state TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL, UNIQUE(task_id,ordinal));
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
 attempt_id TEXT REFERENCES attempts(id), state TEXT NOT NULL, stage TEXT NOT NULL,
 reason TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 provider TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('mail','phone')),
 intent_key TEXT NOT NULL UNIQUE, provider_order_id TEXT,
 state TEXT NOT NULL, currency TEXT NOT NULL, amount_minor INTEGER CHECK(amount_minor>=0),
 receipt TEXT NOT NULL DEFAULT '{}', UNIQUE(provider,provider_order_id));
CREATE TABLE IF NOT EXISTS families (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id),
 region TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_members (
 family_id TEXT NOT NULL REFERENCES families(id), account_id TEXT NOT NULL REFERENCES accounts(id),
 task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), role TEXT NOT NULL CHECK(role IN ('organizer','member')),
 position INTEGER NOT NULL CHECK(position BETWEEN 0 AND 5),
 PRIMARY KEY(family_id,account_id), UNIQUE(family_id,position), UNIQUE(account_id));
CREATE TABLE IF NOT EXISTS proxy_subscriptions (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS proxy_nodes (
 id TEXT PRIMARY KEY, subscription_id TEXT REFERENCES proxy_subscriptions(id),
 name TEXT NOT NULL, protocol TEXT NOT NULL, configuration TEXT NOT NULL, version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proxy_leases (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), node_id TEXT REFERENCES proxy_nodes(id),
 snapshot TEXT NOT NULL, port INTEGER, released_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS exclusive_proxy_port ON proxy_leases(port)
 WHERE released_at IS NULL AND port IS NOT NULL;
CREATE TABLE IF NOT EXISTS assets (
 path TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id), sha256 TEXT NOT NULL);
PRAGMA user_version=1;
"""


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        if (self.root.parent / ('.' + self.root.name + '-restore.json')).exists():
            raise ValueError('interrupted_restore_requires_recovery')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / 'workbench.sqlite3'
        with self.connection() as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise ValueError('unsupported_database_version')
            db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def create_batch(self, request_key, kind, count, snapshot, account_ids=None):
        if not isinstance(request_key, str) or not 8 <= len(request_key) <= 200:
            raise ValueError('request_key_required')
        if kind not in KINDS or type(count) is not int or not 1 <= count <= 100:
            raise ValueError('invalid_batch')
        account_ids = account_ids or []
        if account_ids and (len(account_ids) != count or len(set(account_ids)) != count):
            raise ValueError('invalid_accounts')
        if kind in ('activate', 'verify', 'family') and not account_ids:
            raise ValueError('accounts_required')
        digest = hashlib.sha256(encode([kind, count, snapshot, account_ids]).encode()).hexdigest()
        now, batch = time.time(), identifier('batch')
        with self.transaction() as db:
            existing = db.execute('SELECT id,request_hash FROM batches WHERE request_key=?', (request_key,)).fetchone()
            if existing:
                if existing['request_hash'] != digest:
                    raise ValueError('idempotency_conflict')
                return existing['id']
            db.execute('INSERT INTO batches(id,request_key,request_hash,kind,snapshot,created_at) VALUES(?,?,?,?,?,?)',
                       (batch, request_key, digest, kind, encode(snapshot), now))
            tasks = []
            for n in range(count):
                task = identifier('task')
                tasks.append(task)
                db.execute('INSERT INTO tasks(id,batch_id,ordinal,account_id,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                           (task, batch, n, account_ids[n] if account_ids else None,
                            'waiting' if kind == 'family' and n >= count // 6 * 6 else 'queued', now, now))
            if kind == 'family':
                for start in range(0, count, 6):
                    members = account_ids[start:start+6]
                    regions = {db.execute('SELECT region FROM accounts WHERE id=?', (a,)).fetchone()[0] for a in members}
                    if len(regions) != 1:
                        raise ValueError('family_region_mismatch')
                    family = identifier('family')
                    db.execute('INSERT INTO families VALUES(?,?,?,?)', (family, batch, regions.pop(), 'queued' if len(members) == 6 else 'waiting'))
                    for pos, account in enumerate(members):
                        db.execute('INSERT INTO family_members VALUES(?,?,?,?,?)',
                                   (family, account, tasks[start+pos], 'organizer' if pos == 0 else 'member', pos))
        return batch

    def batches(self):
        with self.connection() as db:
            result = []
            for row in db.execute('SELECT * FROM batches ORDER BY created_at DESC'):
                batch = dict(row)
                batch['snapshot'] = json.loads(batch['snapshot'])
                batch['tasks'] = [dict(t) for t in db.execute('SELECT * FROM tasks WHERE batch_id=? ORDER BY ordinal', (row['id'],))]
                batch['counts'] = {state: sum(t['state'] == state for t in batch['tasks']) for state in STATES}
                result.append(batch)
            return result

    def claim(self):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM tasks WHERE state='running'").fetchone():
                return None
            row = db.execute("SELECT t.*,b.kind,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id "
                             "WHERE t.state='queued' AND b.stopped=0 ORDER BY b.created_at,t.ordinal LIMIT 1").fetchone()
            if row is None:
                return None
            now, attempt = time.time(), identifier('attempt')
            db.execute("UPDATE tasks SET state='running',updated_at=? WHERE id=?", (now, row['id']))
            ordinal = db.execute('SELECT count(*) FROM attempts WHERE task_id=?', (row['id'],)).fetchone()[0] + 1
            db.execute('INSERT INTO attempts VALUES(?,?,?,?,?,NULL)', (attempt, row['id'], ordinal, 'running', now))
            self._event(db, row['id'], attempt, 'running', '', '', now)
            return {**dict(row), 'state': 'running', 'attempt_id': attempt, 'snapshot': json.loads(row['snapshot'])}

    @staticmethod
    def _event(db, task, attempt, state, stage, reason, now):
        db.execute('INSERT INTO events(task_id,attempt_id,state,stage,reason,created_at) VALUES(?,?,?,?,?,?)',
                   (task, attempt, state, stage, reason, now))

    def finish(self, task, attempt, state, stage='', reason='', retryable=False):
        if state not in ('succeeded', 'failed', 'needs_review', 'stopped', 'waiting'):
            raise ValueError('invalid_result')
        if retryable and state != 'failed':
            raise ValueError('invalid_retry')
        with self.transaction() as db:
            now = time.time()
            changed = db.execute("UPDATE attempts SET state=?,finished_at=? WHERE id=? AND task_id=? AND state='running'",
                                 (state, now, attempt, task)).rowcount
            if changed != 1:
                raise ValueError('attempt_not_running')
            db.execute('UPDATE tasks SET state=?,stage=?,reason=?,retryable=?,updated_at=? WHERE id=?',
                       (state, stage, reason, int(retryable), now, task))
            self._event(db, task, attempt, state, stage, reason, now)

    def stop(self, batch):
        with self.transaction() as db:
            db.execute('UPDATE batches SET stopped=1 WHERE id=?', (batch,))
            db.execute("UPDATE tasks SET state='stopped',reason='batch_stopped',updated_at=? WHERE batch_id=? AND state IN ('queued','waiting')", (time.time(), batch))

    def retry(self, task):
        # Keep the same task/account/resources. Each execution gets a new attempt.
        with self.transaction() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            if not row or row['state'] != 'failed' or not row['retryable']:
                raise ValueError('task_not_retryable')
            unresolved = db.execute("SELECT 1 FROM orders WHERE task_id=? AND state IN ('intent','pending','unknown')", (task,)).fetchone()
            if unresolved:
                raise ValueError('order_readback_required')
            db.execute("UPDATE tasks SET state='queued',retryable=0,retry_of=id,updated_at=? WHERE id=?", (time.time(), task))
            db.execute('UPDATE batches SET stopped=0 WHERE id=?', (row['batch_id'],))

    def recover_interrupted(self):
        with self.transaction() as db:
            now = time.time()
            for task in db.execute("SELECT id FROM tasks WHERE state='running'").fetchall():
                self._event(db, task['id'], None, 'needs_review', '', 'interrupted_requires_readback', now)
            db.execute("UPDATE tasks SET state='needs_review',retryable=0,reason='interrupted_requires_readback',updated_at=? WHERE state='running'", (now,))
            db.execute("UPDATE attempts SET state='needs_review',finished_at=? WHERE state='running'", (now,))

    def order_intent(self, task, provider, kind, intent_key, currency, request=None):
        if kind not in ('mail', 'phone') or currency not in ('USD', 'VND') or provider not in ('hero', 'otpgmail'):
            raise ValueError('invalid_order')
        with self.transaction() as db:
            row = db.execute('SELECT * FROM orders WHERE intent_key=?', (intent_key,)).fetchone()
            if row:
                if (row['task_id'], row['provider'], row['kind'], row['currency']) != (task, provider, kind, currency):
                    raise ValueError('order_intent_conflict')
                if request is not None and json.loads(row['receipt']).get('request') != request:
                    raise ValueError('order_intent_conflict')
                return dict(row)
            # Unresolved intents prohibit another purchase, including after restart.
            if db.execute("SELECT 1 FROM orders WHERE task_id=? AND kind=? AND state NOT IN ('unavailable','cancelled')", (task, kind)).fetchone():
                raise ValueError('existing_order_requires_readback')
            key = identifier('order')
            db.execute('INSERT INTO orders(id,task_id,provider,kind,intent_key,state,currency,receipt) VALUES(?,?,?,?,?,?,?,?)',
                       (key, task, provider, kind, intent_key, 'intent', currency,
                        encode({'request': request or {}, 'started_at': time.time()})))
            return dict(db.execute('SELECT * FROM orders WHERE id=?', (key,)).fetchone())

    def orders(self, task, kind=None):
        with self.connection() as db:
            return [dict(row) for row in db.execute('SELECT * FROM orders WHERE task_id=? AND (? IS NULL OR kind=?) ORDER BY rowid', (task, kind, kind))]

    def record_order(self, intent_key, state, receipt, provider_order_id=None, amount_minor=None):
        if state not in ('unknown', 'pending', 'ready', 'completed', 'cancelled', 'unavailable', 'needs_review'):
            raise ValueError('invalid_order_state')
        if amount_minor is not None and (type(amount_minor) is not int or amount_minor < 0):
            raise ValueError('invalid_order_amount')
        with self.transaction() as db:
            row = db.execute('SELECT * FROM orders WHERE intent_key=?', (intent_key,)).fetchone()
            if not row or (provider_order_id and row['provider_order_id'] not in (None, provider_order_id)):
                raise ValueError('order_binding_conflict')
            previous = json.loads(row['receipt'])
            previous['response'] = receipt
            db.execute('UPDATE orders SET state=?,receipt=?,provider_order_id=COALESCE(?,provider_order_id),amount_minor=COALESCE(?,amount_minor) WHERE intent_key=?',
                       (state, encode(previous), provider_order_id, amount_minor, intent_key))

    def account(self, account_id, email, password, region, device_dir, metadata=None, created_at=None):
        if not account_id or not email or not device_dir or region not in ('US', 'CN', ''):
            raise ValueError('invalid_account')
        with self.transaction() as db:
            old = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
            if old and (old['email'].lower() != email.lower() or old['device_dir'] != device_dir):
                raise ValueError('account_identity_conflict')
            if old:
                db.execute('UPDATE accounts SET password=?,metadata=? WHERE id=?',
                           (password or old['password'], encode({**json.loads(old['metadata']), **(metadata or {})}), account_id))
            else:
                db.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?,?)',
                           (account_id, email, password, region, created_at or time.time(), device_dir, encode(metadata or {})))

    def accounts(self):
        with self.connection() as db:
            return [{**dict(row), 'metadata': json.loads(row['metadata'])} for row in db.execute('SELECT * FROM accounts ORDER BY created_at,id')]

    def bind_task(self, task, executor_id=None, account_id=None):
        with self.transaction() as db:
            old = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            if not old or (executor_id and old['executor_id'] not in (None, executor_id)) or (account_id and old['account_id'] not in (None, account_id)):
                raise ValueError('task_binding_conflict')
            db.execute('UPDATE tasks SET executor_id=COALESCE(?,executor_id),account_id=COALESCE(?,account_id),updated_at=? WHERE id=?',
                       (executor_id, account_id, time.time(), task))

    def bind_order(self, intent_key, provider_order_id, state, amount_minor, receipt):
        if not provider_order_id or type(amount_minor) is not int or amount_minor < 0 or state not in ('pending', 'ready', 'completed', 'cancelled'):
            raise ValueError('invalid_receipt')
        with self.transaction() as db:
            row = db.execute('SELECT * FROM orders WHERE intent_key=?', (intent_key,)).fetchone()
            if not row or row['provider_order_id'] not in (None, provider_order_id):
                raise ValueError('order_binding_conflict')
            db.execute('UPDATE orders SET provider_order_id=?,state=?,amount_minor=?,receipt=? WHERE intent_key=?',
                       (provider_order_id, state, amount_minor, encode(receipt), intent_key))

    def save_profile(self, profile):
        with self.transaction() as db:
            cursor = db.execute('INSERT INTO configuration(profile,created_at) VALUES(?,?)', (encode(profile), time.time()))
            return cursor.lastrowid

    def profile(self):
        with self.connection() as db:
            row = db.execute('SELECT * FROM configuration ORDER BY version DESC LIMIT 1').fetchone()
            return {'version': row['version'], **json.loads(row['profile'])} if row else None

    def integrity(self):
        with self.connection() as db:
            return db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok' and not db.execute('PRAGMA foreign_key_check').fetchall()
