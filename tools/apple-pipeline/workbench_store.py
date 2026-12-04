"""Private workbench ledger. Each operation owns its SQLite connection/transaction.

The legacy executors keep their protocol files; this ledger owns scheduling and
resource ownership. No network or executor side effects occur in this module.
"""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import time
import uuid


STATES = ('queued', 'running', 'succeeded', 'failed', 'needs_review', 'stopped', 'waiting')
KINDS = ('create', 'activate', 'verify', 'family', 'proxy_check', 'forward')
# Supplier USD quotes have fractional cents. Store USD millionths, VND dong.
CURRENCY_SCALE = {'USD': 1000000, 'VND': 1}


def journal_mode():
    # https://sqlite.org/wal.html#walreset: the bundled Windows runtime can
    # predate the WAL-reset fix. Rollback journals retain SQLite write locking.
    v = sqlite3.sqlite_version_info
    patched = v >= (3, 51, 3) or (3, 50, 7) <= v < (3, 51, 0) or (3, 44, 6) <= v < (3, 45, 0)
    return 'WAL' if patched else 'DELETE'


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def identifier(prefix):
    return prefix + '-' + uuid.uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS configuration (
 version INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS maintenance (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
 id TEXT PRIMARY KEY, email TEXT NOT NULL COLLATE NOCASE UNIQUE, password TEXT NOT NULL,
 region TEXT NOT NULL, created_at REAL NOT NULL, device_dir TEXT NOT NULL UNIQUE,
 metadata TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS batches (
 id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('create','activate','verify','family','proxy_check','forward')),
 snapshot TEXT NOT NULL, created_at REAL NOT NULL, stopped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id), ordinal INTEGER NOT NULL,
 account_id TEXT REFERENCES accounts(id), executor_id TEXT UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','needs_review','stopped','waiting')),
 stage TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
 retryable INTEGER NOT NULL DEFAULT 0, retry_of TEXT REFERENCES tasks(id),
 created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(batch_id,ordinal));
CREATE TABLE IF NOT EXISTS execution_slots (
 slot INTEGER PRIMARY KEY CHECK(slot BETWEEN 0 AND 3), task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id));
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), ordinal INTEGER NOT NULL,
 state TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL, UNIQUE(task_id,ordinal));
CREATE TABLE IF NOT EXISTS task_inputs (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), input TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operations (
 task_id TEXT NOT NULL REFERENCES tasks(id), step TEXT NOT NULL, state TEXT NOT NULL,
 result TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(task_id,step));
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
CREATE TABLE IF NOT EXISTS resource_bindings (
 kind TEXT NOT NULL, value TEXT NOT NULL COLLATE NOCASE,
 order_id TEXT NOT NULL UNIQUE REFERENCES orders(id), PRIMARY KEY(kind,value));
CREATE TABLE IF NOT EXISTS mailbox_pool (
 order_id TEXT PRIMARY KEY REFERENCES orders(id), source_task_id TEXT NOT NULL REFERENCES tasks(id),
 leased_task_id TEXT UNIQUE REFERENCES tasks(id), state TEXT NOT NULL, proof TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS mailbox_reuses (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), order_id TEXT NOT NULL REFERENCES orders(id),
 source_task_id TEXT NOT NULL REFERENCES tasks(id), proof TEXT NOT NULL, created_at REAL NOT NULL);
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
CREATE TABLE IF NOT EXISTS proxy_current (
 subscription_id TEXT NOT NULL REFERENCES proxy_subscriptions(id),
 node_id TEXT NOT NULL REFERENCES proxy_nodes(id), PRIMARY KEY(subscription_id,node_id));
CREATE TABLE IF NOT EXISTS proxy_subscription_archives (id TEXT PRIMARY KEY REFERENCES proxy_subscriptions(id));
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
            db.execute('DROP INDEX IF EXISTS one_running_task')
            # Rebuild only the constrained parent table; child FK names stay intact.
            definition = db.execute("SELECT sql FROM sqlite_master WHERE name='batches'").fetchone()[0]
            if "'forward'" not in definition:
                db.execute('PRAGMA foreign_keys=OFF')
                db.execute('BEGIN IMMEDIATE')
                try:
                    definition = db.execute("SELECT sql FROM sqlite_master WHERE name='batches'").fetchone()[0]
                    if "'forward'" not in definition:
                        db.execute(definition.replace('batches', 'batches_forward_migration', 1).replace("'proxy_check'", "'proxy_check','forward'"))
                        db.execute('INSERT INTO batches_forward_migration SELECT * FROM batches')
                        db.execute('DROP TABLE batches')
                        db.execute('ALTER TABLE batches_forward_migration RENAME TO batches')
                        if db.execute('PRAGMA foreign_key_check').fetchone():
                            raise ValueError('forward_migration_integrity_failed')
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    db.execute('PRAGMA foreign_keys=ON')
            from workbench_forwarding import SCHEMA as FORWARDING_SCHEMA
            db.executescript(FORWARDING_SCHEMA)
            # Keep historical reservations while allowing a failed source to be
            # replaced by another mailbox of the same provider.
            definition = db.execute("SELECT sql FROM sqlite_master WHERE name='forwarding_bindings'").fetchone()[0]
            constraint = ',\n UNIQUE(account_id,provider,selector)'
            if constraint in definition:
                db.execute('PRAGMA foreign_keys=OFF')
                db.execute('BEGIN IMMEDIATE')
                try:
                    definition = db.execute("SELECT sql FROM sqlite_master WHERE name='forwarding_bindings'").fetchone()[0]
                    if constraint in definition:
                        db.execute(definition.replace('forwarding_bindings', 'forwarding_bindings_migration', 1).replace(constraint, ''))
                        db.execute('INSERT INTO forwarding_bindings_migration SELECT * FROM forwarding_bindings')
                        db.execute('DROP TABLE forwarding_bindings')
                        db.execute('ALTER TABLE forwarding_bindings_migration RENAME TO forwarding_bindings')
                        if db.execute('PRAGMA foreign_key_check').fetchone():
                            raise ValueError('forward_migration_integrity_failed')
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    db.execute('PRAGMA foreign_keys=ON')
            from workbench_commerce import SCHEMA as COMMERCE_SCHEMA
            db.executescript(COMMERCE_SCHEMA)
            from workbench_family_auto import SCHEMA as FAMILY_AUTO_SCHEMA
            db.executescript(FAMILY_AUTO_SCHEMA)
            from workbench_billing import SCHEMA as BILLING_SCHEMA
            db.executescript(BILLING_SCHEMA)
            from workbench_forge import SCHEMA as FORGE_SCHEMA
            db.executescript(FORGE_SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA journal_mode=' + journal_mode())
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

    def create_batch(self, request_key, kind, count, snapshot, account_ids=None, _db=None):
        if type(snapshot.get('concurrency', 1)) is not int or not 1 <= snapshot.get('concurrency', 1) <= 4:
            raise ValueError('invalid_concurrency')
        if kind == 'family':
            snapshot = {**snapshot, '_systemRecovery': True}
        if not isinstance(request_key, str) or not 8 <= len(request_key) <= 200:
            raise ValueError('request_key_required')
        if kind not in KINDS or type(count) is not int or not 1 <= count <= (100 if kind == 'create' else 10000):
            raise ValueError('invalid_batch')
        account_ids = account_ids or []
        if account_ids and (len(account_ids) != count or len(set(account_ids)) != count):
            raise ValueError('invalid_accounts')
        planner = kind == 'family' and type(snapshot.get('_familyAuto')) is int and 1 <= snapshot['_familyAuto'] <= 100 and count == 1 and not account_ids
        if kind in ('activate', 'verify', 'family', 'forward') and not account_ids and not planner:
            raise ValueError('accounts_required')
        digest = hashlib.sha256(encode([kind, count, snapshot, account_ids]).encode()).hexdigest()
        now, batch = time.time(), identifier('batch')
        with (self.transaction() if _db is None else nullcontext(_db)) as db:
            existing = db.execute('SELECT id,request_hash FROM batches WHERE request_key=?', (request_key,)).fetchone()
            if existing:
                original = db.execute('SELECT snapshot FROM batches WHERE id=?', (existing['id'],)).fetchone()
                frozen = json.loads(original['snapshot'])
                if kind == 'forward' and any(snapshot.get('forwarding', {}).get(k, False if k == 'replaceExisting' else '') != frozen.get('forwarding', {}).get(k, False if k == 'replaceExisting' else '') for k in ('provider', 'selector', 'replaceExisting', 'expected')):
                    raise ValueError('idempotency_conflict')
                legacy_selections = {'proxyNodeId': frozen['_proxy_request']} if '_proxy_request' in frozen else {}
                if ('_creationSelections' in snapshot and snapshot['_creationSelections'] != frozen.get('_creationSelections', legacy_selections)
                        or 'forwardAfterActivation' in snapshot and snapshot['forwardAfterActivation'] != frozen.get('forwardAfterActivation', True)):
                    raise ValueError('idempotency_conflict')
                # The server may have saved a new profile since the response was
                # lost. Compare the request against its ORIGINAL frozen profile.
                replay = hashlib.sha256(encode([kind, count, json.loads(original['snapshot']), account_ids]).encode()).hexdigest()
                if existing['request_hash'] != replay:
                    raise ValueError('idempotency_conflict')
                return existing['id']
            for account in account_ids:
                row = db.execute("SELECT json_extract(metadata,'$.accountState') FROM accounts WHERE id=?", (account,)).fetchone()
                if row and row[0] == 'disabled':
                    raise ValueError('account_protected')
            db.execute('INSERT INTO batches(id,request_key,request_hash,kind,snapshot,created_at) VALUES(?,?,?,?,?,?)',
                       (batch, request_key, digest, kind, encode(snapshot), now))
            tasks = []
            for n in range(count):
                task = identifier('task')
                tasks.append(task)
                db.execute('INSERT INTO tasks(id,batch_id,ordinal,account_id,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                           (task, batch, n, account_ids[n] if account_ids else None,
                            'waiting' if kind == 'family' and not planner else 'queued', now, now))
                if kind == 'activate':
                    sources = db.execute("SELECT t.id FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? AND b.kind='create' AND t.state='needs_review'", (account_ids[n],)).fetchall()
                    if len(sources) == 1:
                        db.execute('UPDATE tasks SET retry_of=? WHERE id=?', (sources[0]['id'], task))
            if kind == 'family' and not planner:
                for account, task in zip(account_ids, tasks):
                    region = db.execute('SELECT region FROM accounts WHERE id=?', (account,)).fetchone()[0]
                    # Fill only an untouched partial group in the same region.
                    # Existing tasks retain their batch, role and frozen profile.
                    partial = db.execute("SELECT f.id,count(m.account_id) AS size FROM families f "
                        "JOIN family_members m ON m.family_id=f.id JOIN tasks t ON t.id=m.task_id "
                        "JOIN batches b ON b.id=t.batch_id WHERE f.region=? AND f.state='waiting' AND (?='' OR f.batch_id=?) "
                        "GROUP BY f.id HAVING count(*)<6 AND sum(t.state!='waiting' OR b.stopped!=0)=0 "
                        "AND NOT EXISTS(SELECT 1 FROM family_members x JOIN attempts a ON a.task_id=x.task_id WHERE x.family_id=f.id) "
                        "ORDER BY min(t.created_at),f.id LIMIT 1", (region,batch if snapshot.get('_familyParent') else '',batch)).fetchone()
                    family, pos = (partial['id'], partial['size']) if partial else (identifier('family'), 0)
                    if not partial:
                        db.execute('INSERT INTO families VALUES(?,?,?,?)', (family, batch, region, 'waiting'))
                    db.execute('INSERT INTO family_members VALUES(?,?,?,?,?)',
                               (family, account, task, 'organizer' if pos == 0 else 'member', pos))
                    if pos == 5:
                        db.execute("UPDATE families SET state='queued' WHERE id=?", (family,))
                        db.execute("UPDATE tasks SET state='queued',updated_at=? WHERE id IN (SELECT task_id FROM family_members WHERE family_id=?)", (now, family))
        return batch

    def batches(self):
        with self.connection() as db:
            result = []
            for row in db.execute('SELECT * FROM batches ORDER BY created_at DESC'):
                batch = dict(row)
                batch['snapshot'] = json.loads(batch['snapshot'])
                batch['tasks'] = [dict(t) for t in db.execute('SELECT t.*,a.email FROM tasks t LEFT JOIN accounts a ON a.id=t.account_id WHERE t.batch_id=? ORDER BY t.ordinal', (row['id'],))]
                if batch['kind'] == 'forward':
                    for task in batch['tasks']:
                        task['readbackRetry'] = task['state'] == 'needs_review'
                if batch['kind'] == 'family' and batch['snapshot'].get('_systemRecovery'):
                    from workbench_recovery import RECOVERABLE
                    for task in batch['tasks']:
                        task['recovering'] = task['state'] in ('needs_review','waiting') and task['reason'] in RECOVERABLE
                batch['counts'] = {state: sum(t['state'] == state for t in batch['tasks']) for state in STATES}
                result.append(batch)
            return result

    def claim(self):
        with self.transaction() as db:
            active = db.execute("SELECT t.batch_id,b.kind,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.state='running'").fetchall()
            row = db.execute("SELECT t.*,b.kind,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id "
                             "WHERE t.state='queued' AND b.stopped=0 ORDER BY b.created_at,t.ordinal LIMIT 1").fetchone()
            if row is None:
                return None
            snapshot = json.loads(row['snapshot'])
            limit = snapshot.get('concurrency', 1) if row['kind'] == 'create' else 1
            if type(limit) is not int or not 1 <= limit <= 4:
                raise ValueError('invalid_concurrency')
            # One batch owns the creation lane; non-create operations stay exclusive.
            if active and (row['kind'] != 'create' or len(active) >= limit or
                           any(r['kind'] != 'create' or r['batch_id'] != row['batch_id'] for r in active)):
                return None
            occupied = {r[0] for r in db.execute('SELECT slot FROM execution_slots')}
            slot = next((n for n in range(4) if n not in occupied), None)
            if slot is None:
                return None
            now, attempt = time.time(), identifier('attempt')
            db.execute('INSERT INTO execution_slots VALUES(?,?)', (slot, row['id']))
            db.execute("UPDATE tasks SET state='running',updated_at=? WHERE id=?", (now, row['id']))
            ordinal = db.execute('SELECT count(*) FROM attempts WHERE task_id=?', (row['id'],)).fetchone()[0] + 1
            db.execute('INSERT INTO attempts VALUES(?,?,?,?,?,NULL)', (attempt, row['id'], ordinal, 'running', now))
            self._event(db, row['id'], attempt, 'running', '', '', now)
            return {**dict(row), 'state': 'running', 'attempt_id': attempt, 'snapshot': snapshot, 'runner_slot': slot}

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
            owner = db.execute('SELECT t.account_id,b.kind FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=?', (task,)).fetchone()
            if owner and owner['kind'] == 'forward' and state == 'waiting' and db.execute("SELECT 1 FROM operations WHERE task_id=? AND state='unknown'", (task,)).fetchone():
                state = 'needs_review'
            changed = db.execute("UPDATE attempts SET state=?,finished_at=? WHERE id=? AND task_id=? AND state='running'",
                                 (state, now, attempt, task)).rowcount
            if changed != 1:
                raise ValueError('attempt_not_running')
            db.execute('DELETE FROM execution_slots WHERE task_id=?', (task,))
            db.execute('UPDATE tasks SET state=?,stage=?,reason=?,retryable=?,updated_at=? WHERE id=?',
                       (state, stage, reason, int(retryable), now, task))
            self._event(db, task, attempt, state, stage, reason, now)
            if owner['account_id'] and owner['kind'] in ('create', 'activate') and state == 'succeeded':
                snapshot = db.execute('SELECT b.snapshot FROM batches b JOIN tasks t ON t.batch_id=b.id WHERE t.id=?', (task,)).fetchone()
                if json.loads(snapshot[0]).get('forwardAfterActivation') is True:
                    db.execute("INSERT OR IGNORE INTO forwarding_automatic(account_id,source_task,state) VALUES(?,?,'waiting')", (owner['account_id'], task))
            if owner['account_id'] and owner['kind'] == 'verify':
                record = db.execute('SELECT metadata FROM accounts WHERE id=?', (owner['account_id'],)).fetchone()
                metadata = json.loads(record['metadata'])
                metadata['lastVerification'] = {'at': now, 'state': state, 'reason': reason}
                db.execute('UPDATE accounts SET metadata=? WHERE id=?', (encode(metadata), owner['account_id']))
            if owner['account_id'] and owner['kind'] == 'activate' and state == 'succeeded':
                source = db.execute('SELECT retry_of FROM tasks WHERE id=?', (task,)).fetchone()['retry_of']
                if source:
                    changed = db.execute("UPDATE tasks SET state='succeeded',stage='verify',reason='activation_recovered_by_linked_task',retryable=0,updated_at=? WHERE id=? AND account_id=? AND state='needs_review'", (now, source, owner['account_id'])).rowcount
                    if changed:
                        self._event(db, source, None, 'succeeded', 'verify', 'activation_recovered_by_linked_task', now)

    def stop(self, batch):
        with self.transaction() as db:
            db.execute('UPDATE batches SET stopped=1 WHERE id=?', (batch,))
            children=[r[0] for r in db.execute("SELECT id FROM batches WHERE json_extract(snapshot,'$._familyParent') IN (SELECT id FROM tasks WHERE batch_id=?)",(batch,))]
            for child in children:
                db.execute('UPDATE batches SET stopped=1 WHERE id=?',(child,))
                db.execute("UPDATE tasks SET state='stopped',reason='batch_stopped',updated_at=? WHERE batch_id=? AND state IN ('queued','waiting')",(time.time(),child))
            db.execute("UPDATE tasks SET state='stopped',reason='batch_stopped',updated_at=? WHERE batch_id=? AND state IN ('queued','waiting')", (time.time(), batch))

    def retry(self, task):
        # Keep the same task/account/resources. Each execution gets a new attempt.
        with self.transaction() as db:
            if db.execute('SELECT 1 FROM mailbox_pool WHERE source_task_id=?', (task,)).fetchone() or db.execute('SELECT 1 FROM mailbox_reuses WHERE source_task_id=?', (task,)).fetchone():
                raise ValueError('mailbox_retained')
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            forward_readback = row and row['state'] == 'needs_review' and db.execute("SELECT 1 FROM batches WHERE id=? AND kind='forward'", (row['batch_id'],)).fetchone()
            if not forward_readback and (not row or row['state'] != 'failed' or not row['retryable']):
                raise ValueError('task_not_retryable')
            unresolved = db.execute("SELECT 1 FROM orders WHERE task_id=? AND state IN ('intent','pending','unknown','needs_review')", (task,)).fetchone()
            if unresolved:
                raise ValueError('order_readback_required')
            db.execute("UPDATE tasks SET state='queued',retryable=0,retry_of=COALESCE(retry_of,id),updated_at=? WHERE id=?", (time.time(), task))
            db.execute('UPDATE batches SET stopped=0 WHERE id=?', (row['batch_id'],))

    def recover_interrupted(self):
        with self.transaction() as db:
            now = time.time()
            for task in db.execute("SELECT id FROM tasks WHERE state='running'").fetchall():
                self._event(db, task['id'], None, 'needs_review', '', 'interrupted_requires_readback', now)
            db.execute("UPDATE tasks SET state='needs_review',retryable=0,reason='interrupted_requires_readback',updated_at=? WHERE state='running'", (now,))
            db.execute("UPDATE attempts SET state='needs_review',finished_at=? WHERE state='running'", (now,))
            db.execute('DELETE FROM execution_slots')

    def continue_waiting(self, task):
        # This is admission to the existing executor, never an override for an
        # ambiguous mutation. Resource executors read the bound order first.
        allowed = {'phone_order_pending', 'mailbox_order_pending',
                   'billing_source_unavailable', 'billing_source_invalid', 'billing_source_busy', 'billing_source_limited',
                   'family_candidates_insufficient', 'subscription_balance_unconfirmed', 'gift_pool_empty', 'subscription_billing_required', 'subscription_auth_required',
                   'subscription_disabled', 'subscription_balance_insufficient', 'family_account_not_activated',
                   'family_preflight_required', 'family_not_eligible', 'family_existing_membership',
                   'family_organizer_not_ready', 'subscription_payment_required',
                   'us_gift_card_and_subscription_verification_required',
                   'account_region_requires_verification', 'account_password_required'}
        with self.transaction() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            if row and db.execute("SELECT 1 FROM batches WHERE id=? AND kind='forward'", (row['batch_id'],)).fetchone():
                allowed |= {'forward_hme_unavailable', 'account_not_activated', 'forward_hme_read_required',
                            'forward_bound_mailbox_unavailable', 'forward_source_unavailable',
                            'forward_source_rate_limited', 'forward_receipt_bridge_required',
                            'forward_source_not_configured',
                            'forward_receipt_draining', 'forward_mapping_unavailable'}
            if not row or row['state'] != 'waiting' or row['reason'] not in allowed:
                raise ValueError('task_not_continuable')
            if db.execute("SELECT 1 FROM operations WHERE task_id=? AND state!='succeeded' AND NOT(step='subscription-buy' AND state='rejected')", (task,)).fetchone():
                raise ValueError('operation_requires_readback')
            if db.execute("SELECT 1 FROM orders WHERE task_id=? AND (state IN ('unknown','intent','needs_review') OR (state='pending' AND provider_order_id IS NULL))", (task,)).fetchone():
                raise ValueError('order_readback_required')
            now = time.time()
            db.execute("UPDATE tasks SET state='queued',updated_at=? WHERE id=?", (now, task))
            db.execute('UPDATE batches SET stopped=0 WHERE id=?', (row['batch_id'],))
            self._event(db, task, None, 'queued', row['stage'], 'continued_existing_task', now)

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
            # A replacement is a new bounded round, never permission to skip an
            # unresolved order. Every earlier round remains attached to this task.
            replacement = (request or {}).get('replacement', 0)
            if type(replacement) is not int or not 0 <= replacement <= 3 or (replacement and kind != 'phone'):
                raise ValueError('replacement_limit')
            previous = db.execute("SELECT * FROM orders WHERE task_id=? AND kind=? AND state NOT IN ('unavailable','cancelled','discarded')", (task, kind)).fetchall()
            if replacement:
                saved = [json.loads(r['receipt']).get('request', {}) for r in previous]
                offer = (request or {}).get('offer', {})
                if (len(previous) != replacement or {r.get('replacement', 0) for r in saved} != set(range(replacement))
                        or any(r['state'] != 'ready' or r['provider'] != provider for r in previous)
                        or any(r.get('iso') != request.get('iso') or any(r.get('offer', {}).get(k) != offer.get(k) for k in ('country','service')) for r in saved)):
                    raise ValueError('existing_order_requires_readback')
            elif previous:
                raise ValueError('existing_order_requires_readback')
            key = identifier('order')
            db.execute('INSERT INTO orders(id,task_id,provider,kind,intent_key,state,currency,receipt) VALUES(?,?,?,?,?,?,?,?)',
                       (key, task, provider, kind, intent_key, 'intent', currency,
                        encode({'request': request or {}, 'started_at': time.time()})))
            return dict(db.execute('SELECT * FROM orders WHERE id=?', (key,)).fetchone())

    def orders(self, task, kind=None):
        with self.connection() as db:
            return [dict(row) for row in db.execute('SELECT * FROM orders WHERE (task_id=? OR id IN (SELECT order_id FROM mailbox_reuses WHERE task_id=?)) AND (? IS NULL OR kind=?) ORDER BY rowid', (task, task, kind, kind))]

    def record_order(self, intent_key, state, receipt, provider_order_id=None, amount_minor=None):
        if state not in ('unknown', 'pending', 'ready', 'completed', 'cancelled', 'unavailable', 'needs_review', 'discarded'):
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

    def account(self, account_id, email, password, region, device_dir, metadata=None, created_at=None, fill_password=False):
        if not account_id or not email or not device_dir or not re.fullmatch(r'(?:[A-Z]{2})?', region):
            raise ValueError('invalid_account')
        with self.transaction() as db:
            old = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
            if old and (old['email'].lower() != email.lower() or old['device_dir'] != device_dir):
                raise ValueError('account_identity_conflict')
            if old:
                if fill_password:
                    password = old['password'] or password
                if region and old['region'] and region != old['region']:
                    raise ValueError('account_region_conflict')
                db.execute('UPDATE accounts SET password=?,region=?,metadata=? WHERE id=?',
                           (password or old['password'], region or old['region'], encode({**json.loads(old['metadata']), **(metadata or {})}), account_id))
            else:
                db.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?,?)',
                           (account_id, email, password, region, created_at or 0, device_dir, encode(metadata or {})))

    def accounts(self):
        with self.connection() as db:
            return [{**dict(row), 'metadata': json.loads(row['metadata'])} for row in db.execute("SELECT * FROM accounts WHERE COALESCE(json_extract(metadata,'$.archived'),0)=0 ORDER BY created_at,id")]

    def account_details(self, account):
        with self.connection() as db:
            if not db.execute('SELECT 1 FROM accounts WHERE id=?', (account,)).fetchone():
                raise ValueError('account_not_found')
            orders = [dict(row) for row in db.execute('SELECT o.id,o.provider,o.kind,o.provider_order_id,o.state,o.currency,o.amount_minor FROM orders o WHERE o.task_id IN (SELECT id FROM tasks WHERE account_id=?) OR o.id IN (SELECT r.order_id FROM mailbox_reuses r JOIN tasks t ON t.id=r.task_id WHERE t.account_id=?) ORDER BY o.rowid', (account, account))]
            attempts = [dict(row) for row in db.execute('SELECT a.id,a.task_id,a.ordinal,a.state,a.started_at,a.finished_at,b.kind FROM attempts a JOIN tasks t ON t.id=a.task_id JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? ORDER BY a.started_at DESC', (account,))]
            return {'orders': orders, 'attempts': attempts}

    def bind_task(self, task, executor_id=None, account_id=None):
        with self.transaction() as db:
            old = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            if not old or (executor_id and old['executor_id'] not in (None, executor_id)) or (account_id and old['account_id'] not in (None, account_id)):
                raise ValueError('task_binding_conflict')
            db.execute('UPDATE tasks SET executor_id=COALESCE(?,executor_id),account_id=COALESCE(?,account_id),updated_at=? WHERE id=?',
                       (executor_id, account_id, time.time(), task))

    def task_input(self, task, seed=None):
        with self.transaction() as db:
            row = db.execute('SELECT input FROM task_inputs WHERE task_id=?', (task,)).fetchone()
            if row:
                return json.loads(row['input'])
            if seed is None:
                return None
            db.execute('INSERT INTO task_inputs VALUES(?,?)', (task, encode(seed)))
            return seed

    def progress(self, task, attempt, stage, reason=''):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM attempts WHERE id=? AND task_id=? AND state='running'", (attempt, task)).fetchone():
                raise ValueError('attempt_not_running')
            now = time.time()
            db.execute('UPDATE tasks SET stage=?,reason=?,updated_at=? WHERE id=?', (stage, reason, now, task))
            self._event(db, task, attempt, 'running', stage, reason, now)

    def running(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT t.*,a.id AS attempt_id,b.kind,b.snapshot FROM tasks t JOIN attempts a ON a.task_id=t.id JOIN batches b ON b.id=t.batch_id WHERE t.state='running' AND a.state='running'")]

    def families(self):
        with self.connection() as db:
            result = []
            for row in db.execute('SELECT * FROM families ORDER BY rowid DESC'):
                family = dict(row)
                commerce = db.execute('SELECT state,paid_bytes,auto_renew,expires_at,checked_at,reason FROM family_commerce WHERE family_id=?', (row['id'],)).fetchone()
                family['commerce'] = dict(commerce) if commerce else None
                family['members'] = [dict(member) for member in db.execute(
                    'SELECT m.*,a.email,t.state,t.stage,t.reason,b.snapshot FROM family_members m JOIN accounts a ON a.id=m.account_id JOIN tasks t ON t.id=m.task_id JOIN batches b ON b.id=t.batch_id WHERE m.family_id=? ORDER BY m.position', (row['id'],))]
                from workbench_recovery import RECOVERABLE
                for member in family['members']:
                    member['recovering'] = bool(json.loads(member.pop('snapshot')).get('_systemRecovery') and member['state'] in ('needs_review','waiting') and member['reason'] in RECOVERABLE)
                states = ['running' if member['recovering'] else member['state'] for member in family['members']]
                family['state'] = 'waiting'
                if len(states) == 6:
                    if all(s == 'succeeded' for s in states):
                        family['state'] = 'succeeded'
                    elif all(s == 'stopped' for s in states):
                        family['state'] = 'stopped'
                    else:
                        family['state'] = next((state for state in ('running', 'needs_review', 'failed', 'waiting', 'queued') if state in states), 'waiting')
                result.append(family)
            return result

    def family_task(self, task):
        with self.transaction() as db:
            row = db.execute('SELECT m.*,f.region,(SELECT account_id FROM family_members WHERE family_id=m.family_id AND position=0) AS organizer FROM family_members m JOIN families f ON f.id=m.family_id WHERE task_id=?', (task,)).fetchone()
            if not row:
                return None
            result = dict(row)
            regions = {r[0] for r in db.execute('SELECT a.region FROM accounts a JOIN family_members m ON m.account_id=a.id WHERE m.family_id=?', (row['family_id'],))}
            if len(regions) == 1 and '' not in regions and not row['region']:
                result['region'] = regions.pop()
                db.execute('UPDATE families SET region=? WHERE id=?', (result['region'], row['family_id']))
            if len(regions - {''}) > 1:
                raise ValueError('family_region_mismatch')
            return result

    def begin_operation(self, task, step):
        with self.transaction() as db:
            row = db.execute('SELECT state,result FROM operations WHERE task_id=? AND step=?', (task, step)).fetchone()
            if row:
                if step == 'subscription-buy' and row['state']=='rejected':
                    db.execute("UPDATE operations SET state='unknown',result='{}' WHERE task_id=? AND step=?",(task,step))
                    return {'existing':False}
                if row['state'] != 'succeeded':
                    raise ValueError('operation_requires_readback')
                return {'existing': True, 'result': json.loads(row['result'])}
            db.execute("INSERT INTO operations(task_id,step,state) VALUES(?,?,'unknown')", (task, step))
            return {'existing': False}

    def finish_operation(self, task, step, result):
        with self.transaction() as db:
            if db.execute("UPDATE operations SET state='succeeded',result=? WHERE task_id=? AND step=? AND state='unknown'", (encode(result), task, step)).rowcount != 1:
                raise ValueError('operation_not_pending')

    def bind_order(self, intent_key, provider_order_id, state, amount_minor, receipt):
        if not provider_order_id or type(amount_minor) is not int or amount_minor < 0 or state not in ('pending', 'ready', 'completed', 'cancelled'):
            raise ValueError('invalid_receipt')
        with self.transaction() as db:
            row = db.execute('SELECT * FROM orders WHERE intent_key=?', (intent_key,)).fetchone()
            if not row or row['provider_order_id'] not in (None, provider_order_id):
                raise ValueError('order_binding_conflict')
            db.execute('UPDATE orders SET provider_order_id=?,state=?,amount_minor=?,receipt=? WHERE intent_key=?',
                       (provider_order_id, state, amount_minor, encode(receipt), intent_key))

    def bind_resource(self, order, kind, value):
        with self.transaction() as db:
            existing = db.execute('SELECT order_id FROM resource_bindings WHERE kind=? AND value=?', (kind, value)).fetchone()
            if existing:
                if existing['order_id'] != order:
                    raise ValueError('resource_already_bound')
                return
            if kind == 'mail' and db.execute('SELECT 1 FROM accounts WHERE email=? COLLATE NOCASE', (value,)).fetchone():
                raise ValueError('resource_already_registered')
            if kind == 'phone':
                for account in db.execute('SELECT metadata FROM accounts'):
                    bound = str(json.loads(account['metadata']).get('phone', '')).lstrip('+')
                    if bound and bound == value.lstrip('+'):
                        raise ValueError('resource_already_registered')
            db.execute('INSERT INTO resource_bindings VALUES(?,?,?)', (kind, value, order))

    def save_profile(self, profile):
        with self.transaction() as db:
            cursor = db.execute('INSERT INTO configuration(profile,created_at) VALUES(?,?)', (encode(profile), time.time()))
            return cursor.lastrowid

    def maintenance(self, name, value=None):
        with self.transaction() as db:
            if value is not None:
                db.execute('INSERT INTO maintenance VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value', (name, encode(value)))
            row = db.execute('SELECT value FROM maintenance WHERE name=?', (name,)).fetchone()
            return json.loads(row['value']) if row else None

    def profile(self):
        with self.connection() as db:
            row = db.execute('SELECT * FROM configuration ORDER BY version DESC LIMIT 1').fetchone()
            return {'version': row['version'], **json.loads(row['profile'])} if row else None

    def integrity(self):
        with self.connection() as db:
            return db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok' and not db.execute('PRAGMA foreign_key_check').fetchall()
