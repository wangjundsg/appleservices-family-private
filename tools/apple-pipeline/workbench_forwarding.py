"""Forwarding reservations in the existing ledger; providers own their mail secrets."""
import hashlib
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from workbench_store import encode, identifier

SCHEMA = """
CREATE TABLE IF NOT EXISTS forwarding_bindings (
 id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
 provider TEXT NOT NULL CHECK(provider IN ('domain','outlook')), selector TEXT NOT NULL,
 address TEXT NOT NULL COLLATE NOCASE UNIQUE, source TEXT NOT NULL,
 state TEXT NOT NULL, created_at REAL NOT NULL, confirmed_at REAL);
CREATE TABLE IF NOT EXISTS forwarding_tasks (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), binding_id TEXT NOT NULL REFERENCES forwarding_bindings(id));
CREATE TABLE IF NOT EXISTS forwarding_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL REFERENCES accounts(id),
 task_id TEXT NOT NULL REFERENCES tasks(id), binding_id TEXT NOT NULL REFERENCES forwarding_bindings(id),
 previous_address TEXT NOT NULL, confirmed_at REAL NOT NULL, UNIQUE(task_id));
CREATE TABLE IF NOT EXISTS forwarding_messages (
 source TEXT NOT NULL, message_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
 received_at TEXT NOT NULL, PRIMARY KEY(source,message_id));
CREATE TABLE IF NOT EXISTS forwarding_resource_mappings (
 account_id TEXT PRIMARY KEY REFERENCES accounts(id), remote_id TEXT NOT NULL UNIQUE,
 source TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS forwarding_automatic (
 account_id TEXT PRIMARY KEY REFERENCES accounts(id), source_task TEXT NOT NULL REFERENCES tasks(id),
 batch_id TEXT REFERENCES batches(id), state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');
"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def client_config(store, provider):
    try:
        config = json.loads((store.root / 'assets/config/forwarding-clients.json').read_text(encoding='utf-8'))[provider]
        base = config['url'].rstrip('/')
        parsed = urlsplit(base)
        if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost')
                or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path):
            raise ValueError()
        if not isinstance(config['key'], str) or not config['key']:
            raise ValueError()
        return {'url': base, 'key': config['key']}
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('forward_source_not_configured') from None


def request_source(config, path, body=None):
    request = Request(config['url'] + path, data=None if body is None else encode(body).encode(),
                      headers={'Authorization': 'Bearer ' + config['key'], 'Content-Type': 'application/json'})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=30) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError('forward_source_response_invalid')
            return json.loads(raw)
    except HTTPError as error:
        # Do not log provider responses: they can contain messages and tokens.
        if error.code == 429:
            raise ValueError('forward_source_rate_limited') from None
        category = ''
        try:
            body = json.loads(error.read(4096))
            code = body.get('code') or body.get('error')
            if isinstance(code, str) and re.fullmatch(r'(?:external_receipt_|forward_|domain_|ADMIN_MAIL_)[a-zA-Z0-9_]{1,70}', code):
                category = ':' + code
        except (ValueError, AttributeError):
            pass
        if category == ':external_receipt_superseded':
            raise ValueError('forward_superseded') from None
        raise ValueError('forward_source_http_' + str(error.code) + category) from None
    except (URLError, TimeoutError, OSError):
        raise ValueError('forward_source_unavailable') from None
    except json.JSONDecodeError:
        raise ValueError('forward_source_response_invalid') from None


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9.!#$%&\x27*+/=?^_`{|}~-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', value):
        raise ValueError('forward_address_invalid')
    return value.lower()


def inventory(store, provider, call=request_source):
    config = client_config(store, provider)
    path = '/api/forwarding/domains' if provider == 'domain' else '/api/v1/forwarding-mailboxes'
    data = call(config, path)
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise ValueError('forward_source_response_invalid')
    return config, data['items']


def catalog(store, call=request_source):
    result = {'domain': [], 'outlook': [], 'errors': {}}
    for provider in ('domain', 'outlook'):
        try:
            _, result[provider] = inventory(store, provider, call)
        except ValueError as error:
            result['errors'][provider] = str(error)
    return result


def start(store, request, call=request_source):
    provider, selector = request.get('provider'), request.get('selector', '')
    replace = request.get('replaceExisting', False)
    expected = None
    if 'expectedOperation' in request or 'expectedAddress' in request:
        operation = request.get('expectedOperation')
        if not replace or not isinstance(operation, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', operation):
            raise ValueError('forward_expected_binding_invalid')
        expected = {'operation': operation, 'address': address(request.get('expectedAddress'))}
    if type(replace) is not bool or replace and provider != 'auto':
        raise ValueError('forward_replacement_invalid')
    if provider not in ('domain', 'outlook', 'auto') or not isinstance(selector, str):
        raise ValueError('forward_source_invalid')
    accounts = request.get('accounts')
    if not isinstance(accounts, list) or not accounts or len(accounts) > 100:
        raise ValueError('invalid_accounts')
    with store.connection() as db:
        old = db.execute('SELECT id,snapshot FROM batches WHERE request_key=?', (request['requestKey'],)).fetchone()
    if old:
        snapshot = json.loads(old['snapshot'])
        if (snapshot.get('forwarding', {}).get('provider') != provider or snapshot['forwarding'].get('selector') != selector
                or snapshot['forwarding'].get('replaceExisting', False) != replace
                or snapshot['forwarding'].get('expected') != expected):
            raise ValueError('idempotency_conflict')
        return {'id': store.create_batch(request['requestKey'], 'forward', len(accounts), snapshot, accounts)}
    config, items = inventory(store, 'domain' if provider == 'auto' else provider, call)
    if provider == 'domain' and selector not in items:
        raise ValueError('forward_domain_not_enabled')
    if provider in ('outlook', 'auto') and selector:
        raise ValueError('forward_outlook_auto_assignment_required')
    # Service credentials, like existing resource snapshots, remain in the private ledger.
    snapshot = {'forwarding': {'provider': provider, 'selector': selector, 'client': config,
                              'receiptClient': client_config(store, 'receipt'), 'businessClient': client_config(store, 'domain')}}
    if replace:
        snapshot['forwarding']['replaceExisting'] = True
    if expected:
        snapshot['forwarding']['expected'] = expected
    if provider == 'auto':
        if not all(isinstance(item, str) for item in items):
            raise ValueError('forward_source_response_invalid')
        domains = sorted(set(items))
        if len(domains) != 2 or any(address('check@' + d).split('@')[1] != d for d in domains):
            raise ValueError('forward_two_domains_required')
        try:
            outlook = client_config(store, 'outlook')
        except ValueError:
            outlook = None
        snapshot['forwarding'].update(domains=domains, clients={'domain': config, 'outlook': outlook})
    with store.transaction() as db:
        # Another caller may have committed while inventory was being read.
        if db.execute('SELECT 1 FROM batches WHERE request_key=?', (request['requestKey'],)).fetchone():
            return {'id': store.create_batch(request['requestKey'], 'forward', len(accounts), snapshot, accounts, _db=db)}
        for account in accounts:
            if not db.execute('SELECT 1 FROM accounts WHERE id=?', (account,)).fetchone():
                raise ValueError('account_not_found')
            if db.execute("SELECT 1 FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? AND (t.state IN ('queued','running','waiting') OR (b.kind='forward' AND t.state='needs_review'))", (account,)).fetchone():
                raise ValueError('forward_account_busy')
            if replace and db.execute("SELECT 1 FROM tasks t JOIN operations o ON o.task_id=t.id JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? AND b.kind='forward' AND o.state='unknown'", (account,)).fetchone():
                raise ValueError('forward_previous_write_requires_readback')
        return {'id': store.create_batch(request['requestKey'], 'forward', len(accounts), snapshot, accounts, _db=db)}


def task_binding(store, task_id):
    with store.connection() as db:
        row = db.execute('SELECT f.* FROM forwarding_bindings f JOIN forwarding_tasks t ON t.binding_id=f.id WHERE t.task_id=?', (task_id,)).fetchone()
    return dict(row) if row else None


def outlook_candidates(items, aliases):
    if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
        raise ValueError('forward_source_response_invalid')
    bases = {address(a).split('@')[0].split('+')[0] + '@' + address(a).split('@')[1] for a in aliases}
    candidates = []
    for row in items:
        if row.get('authorization_status') != 'ready' or row.get('status') != 'ok' or row.get('reader') != 'graph':
            continue
        dependencies = row.get('protection_mailboxes')
        if not isinstance(dependencies, list) or row.get('occupied') or row.get('reserved'):
            continue
        dependency_bases = {address(a).split('@')[0].split('+')[0] + '@' + address(a).split('@')[1] for a in dependencies}
        if not bases & dependency_bases:
            candidates.append(address(row['address']))
    return candidates


def existing_binding(db, task, choice, observed):
    selected = db.execute('SELECT f.* FROM forwarding_bindings f JOIN forwarding_tasks t ON t.binding_id=f.id WHERE t.task_id=?', (task['id'],)).fetchone()
    if not selected and choice.get('replaceExisting'):
        return None
    if not selected:
        if choice['provider'] == 'auto':
            selected = db.execute("SELECT * FROM forwarding_bindings WHERE account_id=? ORDER BY CASE state WHEN 'confirmed' THEN 0 WHEN 'reserved' THEN 1 ELSE 2 END,created_at DESC LIMIT 1", (task['account_id'],)).fetchone()
        else:
            selected = db.execute("SELECT * FROM forwarding_bindings WHERE account_id=? AND provider=? AND selector=? ORDER BY CASE state WHEN 'confirmed' THEN 0 WHEN 'reserved' THEN 1 ELSE 2 END,created_at DESC LIMIT 1", (task['account_id'], choice['provider'], choice['selector'])).fetchone()
    if not selected:
        return None
    client = choice['clients'][selected['provider']] if choice['provider'] == 'auto' else choice['client']
    if not client:
        raise ValueError('forward_source_not_configured')
    if selected['source'] != client['url']:
        raise ValueError('forward_source_changed')
    uncertain = db.execute("SELECT 1 FROM forwarding_tasks ft JOIN operations o ON o.task_id=ft.task_id WHERE ft.binding_id=? AND ft.task_id!=? AND o.state='unknown'", (selected['id'], task['id'])).fetchone()
    if uncertain and observed.lower() != selected['address']:
        raise ValueError('forward_previous_write_requires_readback')
    db.execute('INSERT OR IGNORE INTO forwarding_tasks VALUES(?,?)', (task['id'], selected['id']))
    return dict(selected)


def reserve(store, task_id, aliases, call=request_source, observed=''):
    with store.connection() as db:
        task = db.execute("SELECT t.*,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=? AND b.kind='forward'", (task_id,)).fetchone()
    if not task or task['state'] != 'running':
        raise ValueError('forward_task_not_running')
    choice = json.loads(task['snapshot'])['forwarding']
    provider, selector = choice['provider'], choice['selector']
    with store.transaction() as db:
        selected = existing_binding(db, task, choice, observed)
        if selected:
            return selected
    candidates = {}
    if provider in ('outlook', 'auto'):
        client = choice['clients']['outlook'] if provider == 'auto' else choice['client']
        try:
            response = call(client, '/api/v1/forwarding-mailboxes') if client else {'items': []}
            candidates[('outlook', '')] = outlook_candidates(response['items'], aliases)
        except ValueError as error:
            if provider != 'auto' or str(error) not in ('forward_source_unavailable', 'forward_source_rate_limited'):
                raise
            candidates[('outlook', '')] = []
    if provider in ('domain', 'auto'):
        for domain in choice['domains'] if provider == 'auto' else [selector]:
            identity = task['account_id'] + ('\0' + task_id if choice.get('replaceExisting') else '')
            candidates[('domain', domain)] = ['apple' + hashlib.sha256((identity + '\0' + domain).encode()).hexdigest()[:24] + '@' + domain]
    with store.transaction() as db:
        selected = existing_binding(db, task, choice, observed)
        if selected:
            return selected
        occupied = {r[0] for r in db.execute('SELECT address FROM forwarding_bindings')}
        if choice.get('expected'):
            occupied.add(choice['expected']['address'])
        if choice.get('replaceExisting') and observed:
            occupied.add(address(observed))
        available = {key: next((a for a in values if a not in occupied), None) for key, values in candidates.items()}
        available = {key: value for key, value in available.items() if value}
        if not available:
            raise ValueError('forward_inventory_exhausted_or_dependency_cycle')
        counts = {(r[0], r[1]): r[2] for r in db.execute('SELECT provider,selector,count(*) FROM forwarding_bindings GROUP BY provider,selector')}
        keys = list(candidates)
        cursor = sum(counts.values()) % len(keys)
        provider, selector = min(available, key=lambda key: (counts.get(key, 0), (keys.index(key) - cursor) % len(keys)))
        client = choice['clients'][provider] if choice['provider'] == 'auto' else choice['client']
        selected = dict(id=identifier('forward'), account_id=task['account_id'], provider=provider,
                        selector=selector, address=available[(provider, selector)], source=client['url'], state='reserved',
                        created_at=time.time(), confirmed_at=None)
        db.execute('INSERT INTO forwarding_bindings VALUES(:id,:account_id,:provider,:selector,:address,:source,:state,:created_at,:confirmed_at)', selected)
        db.execute('INSERT OR IGNORE INTO forwarding_tasks VALUES(?,?)', (task_id, selected['id']))
        return selected


def details(store, account_id):
    with store.connection() as db:
        rows = [dict(r) for r in db.execute('SELECT provider,address,state,confirmed_at FROM forwarding_bindings WHERE account_id=? ORDER BY created_at', (account_id,))]
        pending = db.execute('SELECT state,reason,batch_id FROM forwarding_automatic WHERE account_id=?', (account_id,)).fetchone()
    return {'bindings': rows, 'mail_flow_verified': False, 'automatic': dict(pending) if pending else None}


def automatic(store, call=request_source):
    with store.connection() as db:
        cursor = db.execute("SELECT value FROM maintenance WHERE name='forward-automatic-cursor'").fetchone()
        cursor = int(cursor[0]) if cursor else 0
        pending = db.execute("SELECT rowid AS ordinal,* FROM forwarding_automatic WHERE state='waiting' ORDER BY CASE WHEN rowid>? THEN 0 ELSE 1 END,rowid LIMIT 10", (cursor,)).fetchall()
    scheduled = 0
    for row in pending:
        try:
            with store.connection() as db:
                existing = db.execute("SELECT t.batch_id FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? AND b.kind='forward' ORDER BY b.created_at DESC LIMIT 1", (row['account_id'],)).fetchone()
            result = {'id': existing[0]} if existing else start(store, {'requestKey': 'auto-forward-' + row['source_task'], 'accounts': [row['account_id']], 'provider': 'auto'}, call)
            with store.transaction() as db:
                db.execute("UPDATE forwarding_automatic SET state='scheduled',reason='',batch_id=? WHERE account_id=?", (result['id'], row['account_id']))
            scheduled += 1
        except ValueError as error:
            reason = str(error)
            if not re.fullmatch(r'[a-z0-9_:]{1,120}', reason):
                reason = 'forward_automatic_unavailable'
            with store.transaction() as db:
                db.execute('UPDATE forwarding_automatic SET reason=? WHERE account_id=?', (reason, row['account_id']))
        finally:
            with store.transaction() as db:
                db.execute("INSERT INTO maintenance(name,value) VALUES('forward-automatic-cursor',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (str(row['ordinal']),))
    return {'scheduled': scheduled}


def confirm(store, task_id, observed, previous):
    binding = task_binding(store, task_id)
    if not binding or address(observed) != binding['address']:
        raise ValueError('forward_readback_mismatch')
    with store.transaction() as db:
        current = db.execute("SELECT 1 FROM tasks WHERE id=? AND state='running'", (task_id,)).fetchone()
        prior = db.execute('SELECT id FROM forwarding_history WHERE task_id=?', (task_id,)).fetchone()
        newer = prior and db.execute('SELECT 1 FROM forwarding_history WHERE account_id=? AND id>?', (binding['account_id'], prior[0])).fetchone()
        if not current or newer:
            raise ValueError('forward_confirmation_stale')
        now = time.time()
        db.execute("UPDATE forwarding_bindings SET state='previous' WHERE account_id=? AND state='confirmed' AND id!=?", (binding['account_id'], binding['id']))
        db.execute("UPDATE forwarding_bindings SET state='confirmed',confirmed_at=? WHERE id=?", (now, binding['id']))
        db.execute('INSERT OR IGNORE INTO forwarding_history(account_id,task_id,binding_id,previous_address,confirmed_at) VALUES(?,?,?,?,?)', (binding['account_id'], task_id, binding['id'], previous, now))
    return {'ok': True, 'mail_flow_verified': False}


def source_for_task(store, task_id):
    with store.connection() as db:
        row = db.execute("SELECT b.snapshot FROM batches b JOIN tasks t ON t.batch_id=b.id WHERE t.id=? AND b.kind='forward'", (task_id,)).fetchone()
    if not row:
        raise ValueError('forward_task_not_found')
    source = json.loads(row['snapshot'])['forwarding']
    if source['provider'] == 'auto':
        binding = task_binding(store, task_id)
        if not binding:
            raise ValueError('forward_binding_missing')
        source.update(provider=binding['provider'], selector=binding['selector'], client=source['clients'][binding['provider']])
    return source


def provision(store, task_id, call=request_source, aliases=()):
    binding = task_binding(store, task_id)
    if not binding:
        raise ValueError('forward_binding_missing')
    if binding['provider'] == 'outlook':
        response = call(source_for_task(store, task_id)['client'], '/api/v1/forwarding-mailboxes')
        if binding['address'] not in outlook_candidates(response['items'], aliases):
            raise ValueError('forward_bound_mailbox_unavailable')
        return {'ok': True}
    config = source_for_task(store, task_id)['client']
    observed = call(config, '/api/forwarding/address', {'address': binding['address'], 'read_only': True})
    with store.connection() as db:
        operation = db.execute("SELECT state FROM operations WHERE task_id=? AND step='forward-provision'", (task_id,)).fetchone()
    if observed.get('exists') is True and observed.get('address') == binding['address']:
        if operation and operation['state'] == 'unknown':
            store.finish_operation(task_id, 'forward-provision', {'confirmed': True})
        return {'ok': True}
    intent = store.begin_operation(task_id, 'forward-provision')
    if intent['existing']:
        raise ValueError('forward_provision_readback_mismatch')
    result = call(config, '/api/forwarding/address', {'address': binding['address']})
    if not result.get('ok') or result.get('address') != binding['address']:
        raise ValueError('forward_provision_requires_readback')
    store.finish_operation(task_id, 'forward-provision', {'confirmed': True})
    return {'ok': True}


def read_code(store, task_id, call=request_source):
    binding = task_binding(store, task_id)
    source = source_for_task(store, task_id)
    with store.connection() as db:
        send = db.execute("SELECT result FROM operations WHERE task_id=? AND step='forward-send'", (task_id,)).fetchone()
        excluded = [r[0] for r in db.execute('SELECT message_id FROM forwarding_messages WHERE source=? ORDER BY rowid DESC LIMIT 100', (binding['source'] + '/' + binding['address'],))]
    since = json.loads(send[0]).get('since') if send else None
    if not since:
        raise ValueError('forward_send_time_missing')
    path = '/api/forwarding/code' if binding['provider'] == 'domain' else '/api/v1/code'
    result = call(source['client'], path, {'mailbox': binding['address'], 'since': since,
                  'platform': 'apple', 'wait_seconds': 0, 'exclude_message_ids': excluded})
    if not result.get('ok'):
        return {'ok': False}
    if (result.get('mailbox') != binding['address'] or not re.fullmatch(r'\d{6}', str(result.get('code', '')))
            or not isinstance(result.get('message_id'), str) or not result['message_id']):
        raise ValueError('forward_code_response_invalid')
    with store.transaction() as db:
        db.execute('INSERT INTO forwarding_messages VALUES(?,?,?,?)', (binding['source'] + '/' + binding['address'], result['message_id'], task_id, result['received_at']))
    # OTP only travels through private stdin/stdout to the in-memory executor.
    return {'ok': True, 'code': result['code']}


def resource_mapping(store, task_id, call=request_source):
    binding = task_binding(store, task_id)
    if not binding:
        raise ValueError('forward_binding_missing')
    client = source_for_task(store, task_id)['receiptClient']
    with store.connection() as db:
        account = db.execute('SELECT id,email FROM accounts WHERE id=?', (binding['account_id'],)).fetchone()
        existing = db.execute('SELECT * FROM forwarding_resource_mappings WHERE account_id=?', (account['id'],)).fetchone()
        handoff = db.execute('SELECT remote_id FROM mail_handoffs WHERE account_id=?', (account['id'],)).fetchone()
    if existing:
        if existing['source'] != client['url']:
            raise ValueError('forward_mapping_source_changed')
        return existing['remote_id']
    # The remote upsert is idempotent by workspace_id and never enables the pool.
    result = call(client, '/api/v1/apple-resource-mappings', {'workspace_id': account['id'], 'apple_id': account['email']})
    if not isinstance(result, dict) or not isinstance(result.get('data'), dict):
        raise ValueError('forward_mapping_unconfirmed')
    data = result.get('data', {})
    if (result.get('success') is not True or data.get('workspace_id') != account['id']
            or not isinstance(data.get('apple_id'), str) or data['apple_id'].lower() != account['email'].lower()
            or not isinstance(data.get('account_id'), str) or not re.fullmatch(r'[a-z0-9_-]{1,40}', data['account_id'])
            or data.get('admission') not in ('closed', 'open')):
        raise ValueError('forward_mapping_unconfirmed')
    if handoff and handoff[0] and handoff[0] != data['account_id']:
        raise ValueError('forward_mapping_identity_conflict')
    with store.transaction() as db:
        db.execute('INSERT OR IGNORE INTO forwarding_resource_mappings VALUES(?,?,?,?)', (account['id'], data['account_id'], client['url'], time.time()))
        saved = db.execute('SELECT remote_id,source FROM forwarding_resource_mappings WHERE account_id=?', (account['id'],)).fetchone()
        if tuple(saved) != (data['account_id'], client['url']):
            raise ValueError('forward_mapping_identity_conflict')
    return data['account_id']


def readback_binding(store, task_id, workspace_id):
    binding = task_binding(store, task_id)
    if not binding or binding['account_id'] != workspace_id or binding['state'] != 'confirmed':
        raise ValueError('forward_readback_binding_mismatch')
    with store.connection() as db:
        row = db.execute('SELECT a.email,m.remote_id FROM accounts a JOIN forwarding_resource_mappings m ON m.account_id=a.id WHERE a.id=?', (workspace_id,)).fetchone()
        latest = db.execute('SELECT task_id FROM forwarding_history WHERE account_id=? ORDER BY id DESC LIMIT 1', (workspace_id,)).fetchone()
    if not row or not latest or latest[0] != task_id:
        raise ValueError('forward_readback_operation_mismatch')
    return {'workspace_id': workspace_id, 'account_id': row['remote_id'], 'apple_id': row['email'],
            'operation': task_id, 'provider': binding['provider'], 'address': binding['address']}


def check_expected(store, task_id, observed, call=request_source):
    frozen = source_for_task(store, task_id)
    expected = frozen.get('expected')
    if not expected:
        return {'ok': True}
    remote_id = resource_mapping(store, task_id, call)
    result = call(frozen['receiptClient'], '/api/v1/accounts/' + remote_id + '/receipt')
    data = result.get('data', {}) if isinstance(result, dict) else {}
    current = data.get('receipt', {})
    if result.get('success') is not True or not isinstance(current, dict):
        raise ValueError('forward_expected_readback_unavailable')
    binding = task_binding(store, task_id)
    if current.get('operation') == task_id:
        if current.get('address', '').lower() != binding['address'] or current.get('provider') != binding['provider']:
            raise ValueError('forward_superseded')
        # A replay of this exact task resumes preparation or confirms its write.
        if observed.lower() not in (expected['address'], binding['address']):
            raise ValueError('forward_superseded')
    elif (not data.get('configured') or current.get('operation') != expected['operation']
          or current.get('address', '').lower() != expected['address'] or observed.lower() != expected['address']):
        raise ValueError('forward_superseded')
    return {'ok': True}


def dispatch(store, request):
    operation = request['operation']
    if operation in ('forward_reserve', 'forward_provision', 'forward_code', 'forward_confirm',
                     'forward_receipt_prepare', 'forward_receipt_commit', 'forward_intent', 'forward_observed', 'forward_expected'):
        with store.connection() as db:
            current = db.execute("SELECT 1 FROM tasks t JOIN attempts a ON a.task_id=t.id WHERE t.id=? AND t.state='running' AND a.id=? AND a.state='running'", (request['id'], request.get('attempt'))).fetchone()
        if not current:
            raise ValueError('forward_attempt_not_running')
    if operation == 'forward_catalog':
        return catalog(store)
    if operation == 'forward_automatic':
        return automatic(store)
    if operation == 'forward_busy':
        with store.connection() as db:
            row = db.execute("SELECT 1 FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.account_id=? AND b.kind='forward' AND t.state='running'", (request['account'],)).fetchone()
        return {'busy': bool(row)}
    if operation == 'forward_start':
        return start(store, request)
    if operation == 'forward_queue':
        result = start(store, dict(requestKey=request['requestKey'], accounts=[request['account']],
                                  provider='auto', replaceExisting=True, expectedOperation=request['expectedOperation'], expectedAddress=request['expectedAddress']))
        with store.connection() as db:
            task = db.execute('SELECT id FROM tasks WHERE batch_id=? AND account_id=?', (result['id'], request['account'])).fetchone()
        return {'task': task['id'], 'batch': result['id']}
    if operation == 'forward_reserve':
        return reserve(store, request['id'], request['aliases'], observed=request.get('observed', ''))
    if operation == 'forward_provision':
        return provision(store, request['id'], aliases=request.get('aliases', []))
    if operation == 'forward_code':
        return read_code(store, request['id'])
    if operation == 'forward_details':
        return details(store, request['account'])
    if operation == 'forward_confirm':
        return confirm(store, request['id'], request['observed'], request.get('previous', ''))
    if operation == 'forward_readback_binding':
        return readback_binding(store, request['id'], request['account'])
    if operation == 'forward_expected':
        return check_expected(store, request['id'], request.get('observed', ''))
    if operation in ('forward_receipt_prepare', 'forward_receipt_commit'):
        binding = task_binding(store, request['id'])
        remote_id = resource_mapping(store, request['id'], request_source)
        commit = operation == 'forward_receipt_commit'
        frozen = source_for_task(store, request['id'])
        client = frozen['receiptClient']
        body = {'operation': request['id'], 'provider': binding['provider'], 'address': binding['address'], 'commit': commit}
        if not commit and frozen.get('expected'):
            check_expected(store, request['id'], request.get('previous', ''))
            body.update(expected_operation=frozen['expected']['operation'], expected_address=frozen['expected']['address'])
        result = request_source(client, '/api/v1/accounts/' + remote_id + '/receipt', body)
        if not result.get('success'):
            raise ValueError('forward_receipt_bridge_unconfirmed')
        business_body = {k: v for k, v in body.items() if k not in ('expected_operation', 'expected_address')}
        result = request_source(frozen['businessClient'], '/api/forwarding/binding', {**business_body, 'account_id': remote_id})
        if not result.get('ok'):
            raise ValueError('forward_business_binding_unconfirmed')
        return {'ok': True}
    if operation == 'forward_intent':
        step = request['step']
        if step not in ('forward-send', 'forward-verify', 'forward-switch'):
            raise ValueError('forward_step_invalid')
        with store.connection() as db:
            if db.execute('SELECT 1 FROM operations WHERE task_id=? AND step=?', (request['id'], step)).fetchone():
                return {'existing': True}
        result = store.begin_operation(request['id'], step)
        if not result['existing']:
            with store.transaction() as db:
                db.execute('UPDATE operations SET result=? WHERE task_id=? AND step=?', (encode({'since': request.get('since')}), request['id'], step))
        return result
    if operation == 'forward_observed':
        step = request['step']
        if step not in ('forward-send', 'forward-verify', 'forward-switch'):
            raise ValueError('forward_step_invalid')
        with store.transaction() as db:
            db.execute("UPDATE operations SET state='succeeded' WHERE task_id=? AND step=?", (request['id'], step))
        return {'ok': True}
    raise ValueError('forward_operation_invalid')
