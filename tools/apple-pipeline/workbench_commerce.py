"""Private gift inventory and explicit mail-service export authorizations."""
import hashlib
import re
import time

from workbench_store import encode, identifier

SCHEMA = """
CREATE TABLE IF NOT EXISTS gift_cards (
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, code TEXT NOT NULL,
 tail TEXT NOT NULL, country TEXT NOT NULL CHECK(country='US'),
 state TEXT NOT NULL CHECK(state IN ('available','bound','redeemed','needs_review','invalid')),
 account_id TEXT REFERENCES accounts(id), family_id TEXT REFERENCES families(id),
 task_id TEXT REFERENCES tasks(id), currency TEXT NOT NULL DEFAULT 'USD',
 credit_minor INTEGER CHECK(credit_minor>=0), balance_minor INTEGER CHECK(balance_minor>=0),
 reason TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_gift_per_family ON gift_cards(family_id) WHERE family_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS mail_handoffs (
 account_id TEXT PRIMARY KEY REFERENCES accounts(id), request_key TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','imported','failed','needs_review')),
 remote_id TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
 authorized_at REAL NOT NULL, checked_at REAL);
CREATE TABLE IF NOT EXISTS mail_handoff_requests (
 request_key TEXT PRIMARY KEY, account_ids TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS mail_handoff_items (
 request_key TEXT NOT NULL REFERENCES mail_handoff_requests(request_key), account_id TEXT NOT NULL REFERENCES accounts(id),
 ordinal INTEGER NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', remote_id TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(request_key,account_id));
CREATE TABLE IF NOT EXISTS family_commerce (
 family_id TEXT PRIMARY KEY REFERENCES families(id), account_id TEXT NOT NULL REFERENCES accounts(id),
 state TEXT NOT NULL DEFAULT 'pending', balance_minor INTEGER, currency TEXT NOT NULL DEFAULT 'USD',
 paid_bytes INTEGER, auto_renew INTEGER, expires_at TEXT, checked_at REAL, reason TEXT NOT NULL DEFAULT '');
"""


def import_cards(store, codes):
    if not isinstance(codes, str) or len(codes) > 100000:
        raise ValueError('gift_codes_invalid')
    values = [v.upper() for v in re.split(r'[\s,;，；]+', codes.strip()) if v]
    if not values or len(values) > 2000 or any(not re.fullmatch(r'X[A-Z0-9]{15}', v) for v in values):
        raise ValueError('gift_codes_invalid')
    added, now = 0, time.time()
    with store.transaction() as db:
        for code in values:
            added += db.execute('INSERT OR IGNORE INTO gift_cards '
                '(id,fingerprint,code,tail,country,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',
                (identifier('gift'), hashlib.sha256(code.encode()).hexdigest(), code, code[-4:], 'US', 'available', now, now)).rowcount
    return {'added': added, 'duplicates': len(values)-added}


def cards(store):
    with store.connection() as db:
        return [dict(r) for r in db.execute('SELECT g.id,g.tail,g.country,g.state,g.account_id,g.family_id,g.currency,'
            'g.credit_minor,g.balance_minor,g.reason,g.created_at,g.updated_at,a.email FROM gift_cards g '
            'LEFT JOIN accounts a ON a.id=g.account_id ORDER BY g.created_at DESC,g.id')]


def bind_card(store, task):
    """Caller has completed all group and account preflight before reserving."""
    with store.transaction() as db:
        member = db.execute('SELECT m.*,f.region FROM family_members m JOIN families f ON f.id=m.family_id WHERE m.task_id=?', (task,)).fetchone()
        if not member or member['role'] != 'organizer' or member['region'] != 'US':
            raise ValueError('gift_binding_invalid')
        if db.execute('SELECT count(*) FROM family_members WHERE family_id=?', (member['family_id'],)).fetchone()[0] != 6:
            raise ValueError('family_incomplete')
        card = db.execute('SELECT * FROM gift_cards WHERE family_id=?', (member['family_id'],)).fetchone()
        if card:
            if card['account_id'] != member['account_id'] or card['task_id'] != task:
                raise ValueError('gift_binding_invalid')
            return dict(card)
        card = db.execute("SELECT * FROM gift_cards WHERE state='available' ORDER BY created_at,id LIMIT 1").fetchone()
        if not card:
            raise ValueError('gift_pool_empty')
        db.execute("UPDATE gift_cards SET state='bound',account_id=?,family_id=?,task_id=?,updated_at=? WHERE id=?",
                   (member['account_id'], member['family_id'], task, time.time(), card['id']))
        return dict(db.execute('SELECT * FROM gift_cards WHERE id=?', (card['id'],)).fetchone())


def gift_result(store, task, state, reason='', credit=None, balance=None):
    if state not in ('redeemed', 'needs_review', 'invalid') or any(v is not None and (type(v) is not int or v < 0) for v in (credit, balance)):
        raise ValueError('gift_result_invalid')
    with store.transaction() as db:
        row = db.execute('SELECT * FROM gift_cards WHERE task_id=?', (task,)).fetchone()
        if not row or row['state'] == 'available' or (row['state'] == 'redeemed' and state != 'redeemed'):
            raise ValueError('gift_binding_invalid')
        db.execute('UPDATE gift_cards SET state=?,reason=?,credit_minor=COALESCE(?,credit_minor),balance_minor=COALESCE(?,balance_minor),updated_at=? WHERE id=?',
                   (state, reason, credit, balance, time.time(), row['id']))


def authorize_handoff(store, key, accounts):
    if not isinstance(key, str) or not 8 <= len(key) <= 200 or not isinstance(accounts, list) or not 1 <= len(accounts) <= 10000 or len(set(accounts)) != len(accounts):
        raise ValueError('invalid_accounts')
    with store.transaction() as db:
        prior = db.execute('SELECT account_ids FROM mail_handoff_requests WHERE request_key=?', (key,)).fetchone()
        frozen = encode(sorted(accounts))
        if prior:
            if prior[0] != frozen:
                raise ValueError('idempotency_conflict')
            return {'ok': True}
        for account in accounts:
            health = db.execute("SELECT json_extract(metadata,'$.accountState') FROM accounts WHERE id=?", (account,)).fetchone()
            if health and health[0] == 'disabled':
                raise ValueError('account_protected')
            if not db.execute("SELECT 1 FROM accounts WHERE id=? AND COALESCE(json_extract(metadata,'$.archived'),0)=0", (account,)).fetchone():
                raise ValueError('account_not_found')
        now = time.time()
        db.execute('INSERT INTO mail_handoff_requests VALUES(?,?,?)', (key, frozen, now))
        for ordinal, account in enumerate(accounts):
            db.execute("INSERT INTO mail_handoffs(account_id,request_key,state,authorized_at) VALUES(?,?,'pending',?) "
                       "ON CONFLICT(account_id) DO UPDATE SET request_key=excluded.request_key,state='pending',reason='',authorized_at=excluded.authorized_at", (account, key, now))
            current = db.execute('SELECT * FROM mail_handoffs WHERE account_id=?', (account,)).fetchone()
            db.execute('INSERT INTO mail_handoff_items VALUES(?,?,?,?,?,?)',
                       (key,account,ordinal,current['state'],current['reason'],current['remote_id']))
    return {'ok': True}


def handoffs(store):
    with store.connection() as db:
        return [dict(r) for r in db.execute('SELECT h.*,a.email FROM mail_handoffs h JOIN accounts a ON a.id=h.account_id')]


def handoff_result(store, account, state, reason='', remote=''):
    if state not in ('pending', 'imported', 'failed', 'needs_review') or (state == 'imported' and not remote):
        raise ValueError('handoff_result_invalid')
    with store.transaction() as db:
        db.execute("UPDATE mail_handoff_items SET state=?,reason=?,remote_id=? WHERE account_id=? AND request_key=(SELECT request_key FROM mail_handoffs WHERE account_id=?)", (state,reason,remote,account,account))
        db.execute('UPDATE mail_handoffs SET state=?,reason=?,remote_id=?,checked_at=? WHERE account_id=?',
                   (state, reason, remote, time.time(), account))


def handoff_batches(store):
    with store.connection() as db:
        batches = []
        states = {'pending':'running','imported':'succeeded','failed':'failed','needs_review':'needs_review'}
        for request in db.execute('SELECT * FROM mail_handoff_requests ORDER BY created_at DESC'):
            tasks = []
            for item in db.execute('SELECT i.*,a.email FROM mail_handoff_items i JOIN accounts a ON a.id=i.account_id WHERE request_key=? ORDER BY ordinal', (request['request_key'],)):
                tasks.append({**dict(item),'id':request['request_key']+'/'+item['account_id'],'state':states[item['state']], 'stage':'handoff','retryable':False})
            batches.append({'id':'handoff-'+request['request_key'],'request_key':request['request_key'],'kind':'mail_import','created_at':request['created_at'],'tasks':tasks,
                            'counts':{state:sum(t['state']==state for t in tasks) for state in states.values()}})
        return batches
