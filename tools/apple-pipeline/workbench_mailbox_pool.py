"""Retain paid inboxes after proven SMS failure; lease them to the next task."""
import hashlib
import json
import math
from pathlib import Path
import re
import time

from workbench_store import encode
from workbench_supply import ResourceError, provider_call


def evidence(store, task_id, panel_root, review=None):
    import pipeline
    with store.connection() as db:
        row = db.execute('SELECT t.*,b.kind,b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=?', (task_id,)).fetchone()
    if (not row or row['kind'] != 'create' or row['account_id']
            or row['state'] not in ('needs_review', 'waiting', 'failed')
            or not re.fullmatch(r'reg-[0-9]{8}-[a-f0-9]{16}', row['executor_id'] or '')):
        raise ResourceError('mailbox_reuse_requires_readback')
    folder = Path(panel_root).resolve() / row['executor_id']
    cfg, receipt = pipeline.read(folder / 'input.json'), pipeline.read(folder / 'result.json')
    log = (folder / 'run.jsonl').read_bytes()
    events = [json.loads(line) for line in log.decode('utf-8').splitlines() if line.strip()]
    last = events[-1] if events else {}
    if review is None:
        with store.connection() as db:
            saved = db.execute("SELECT result FROM operations WHERE task_id=? AND step='phone-rejection-review' AND state='succeeded'", (task_id,)).fetchone()
        review = json.loads(saved['result']) if saved else {}
    reviewed = reviewed_rejection(folder, cfg, receipt, log, events, review)
    legacy_change_form = (receipt.get('reason') == 'replacement_number_requires_input'
                          and last.get('state') == 'replacement_number_required'
                          and str(last.get('previous_activation')) == str(cfg['sms']['activation']))
    timed_out = (last.get('kind') == 'final' and last.get('state') == 'waiting_input'
                 and last.get('evidence') in ('phone_step-code-timeout', 'phone_step-number-unavailable')
                 and last.get('phone_code_submitted') is False)
    if (cfg.get('workbench_task') != task_id or cfg.get('job_id') != row['executor_id']
            or not pipeline.managed_browser_flow(cfg) or receipt.get('active')
            or receipt.get('account_created') is not False or receipt.get('stage') != 'create'
            or not (legacy_change_form or timed_out or reviewed)
            or any(folder.glob('phone-*-code-*.json')) or (folder / 'browser.json').exists()
            or (folder / 'cancel.request').exists()):
        raise ResourceError('mailbox_reuse_requires_readback')
    with store.connection() as db:
        if db.execute('SELECT 1 FROM accounts WHERE email=? COLLATE NOCASE', (cfg['email'],)).fetchone():
            raise ResourceError('mailbox_reuse_requires_readback')
    orders = store.orders(task_id)
    if any(o['state'] in ('intent', 'unknown', 'pending', 'needs_review') for o in orders):
        raise ResourceError('order_readback_required')
    mail = [o for o in orders if o['kind'] == 'mail' and o['state'] == 'ready']
    if len(mail) != 1:
        raise ResourceError('mailbox_reuse_binding_invalid')
    mail = mail[0]
    order_path = Path(cfg['otpgmail_order_file']).resolve()
    if not order_path.is_relative_to(folder.resolve()):
        raise ResourceError('mailbox_reuse_binding_invalid')
    bound = pipeline.read(order_path)
    original = json.loads(mail['receipt'])['response']
    if (mail['provider'] != 'otpgmail' or bound['orderId'] != mail['provider_order_id']
            or original['email'].lower() != cfg['email'].lower()
            or bound['email'].lower() != cfg['email'].lower()):
        raise ResourceError('mailbox_reuse_binding_invalid')
    digest = hashlib.sha256(log + encode(cfg).encode() + encode(receipt).encode() + (encode(review).encode() if reviewed else b'')).hexdigest()
    with store.connection() as db:
        owner = db.execute('SELECT b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=?', (mail['task_id'],)).fetchone()
    return {'task': dict(row), 'cfg': cfg, 'mail': mail, 'digest': digest,
            'settings': json.loads(owner['snapshot'])['resources']}


def reviewed_rejection(folder, cfg, receipt, log, events, review):
    # Legacy timeout screens need an explicit local visual review, never an
    # automatic inference from an unknown result. Keep original evidence intact.
    if not review or review.get('conclusion') != 'phone_rejected_before_code':
        return False
    last = events[-1] if events else {}
    tags = [e.get('tag') for e in events if e.get('kind') == 'evidence' and e.get('at') == 'fail-shot']
    filename = review.get('screenshot', '')
    if (Path(filename).name != filename or not filename.endswith('.png') or filename[:-4] not in tags
            or last.get('state') != 'unknown' or last.get('evidence') != 'page_transition_timeout'
            or not any(e.get('state') == 'email_step' for e in events)
            or any(e.get('state') in ('phone_step', 'success') for e in events)):
        return False
    try:
        return review['sha256'] == {
            'screenshot': hashlib.sha256((folder / filename).read_bytes()).hexdigest(),
            'log': hashlib.sha256(log).hexdigest(),
            'input': hashlib.sha256(encode(cfg).encode()).hexdigest(),
            'receipt': hashlib.sha256(encode(receipt).encode()).hexdigest()}
    except (OSError, KeyError):
        return False


def review_phone_rejection(store, task_id, panel_root, screenshot, reviewed_sha256):
    """Local operator only, after inspecting the named rejection screenshot."""
    import pipeline
    with store.connection() as db:
        row = db.execute('SELECT executor_id FROM tasks WHERE id=?', (task_id,)).fetchone()
    if not row or not re.fullmatch(r'reg-[0-9]{8}-[a-f0-9]{16}', row['executor_id'] or ''):
        raise ResourceError('mailbox_reuse_requires_readback')
    folder = Path(panel_root) / row['executor_id']
    if Path(screenshot).name != screenshot or not re.fullmatch(r'[a-f0-9]{64}', reviewed_sha256):
        raise ResourceError('mailbox_reuse_requires_readback')
    review = {'conclusion': 'phone_rejected_before_code', 'screenshot': screenshot,
              'sha256': {'screenshot': reviewed_sha256,
                         'log': hashlib.sha256((folder / 'run.jsonl').read_bytes()).hexdigest(),
                         'input': hashlib.sha256(encode(pipeline.read(folder / 'input.json')).encode()).hexdigest(),
                         'receipt': hashlib.sha256(encode(pipeline.read(folder / 'result.json')).encode()).hexdigest()}}
    evidence(store, task_id, panel_root, review=review)
    existing = store.begin_operation(task_id, 'phone-rejection-review')
    if existing['existing']:
        if existing['result'] != review:
            raise ResourceError('mailbox_reuse_requires_readback')
    else:
        store.finish_operation(task_id, 'phone-rejection-review', review)
    return retain(store, task_id, panel_root)


def retain(store, task_id, panel_root):
    try:
        context = evidence(store, task_id, panel_root)
    except (ResourceError, OSError, ValueError, KeyError, TypeError):
        return False
    with store.transaction() as db:
        task = db.execute('SELECT state,updated_at FROM tasks WHERE id=?', (task_id,)).fetchone()
        if task['updated_at'] != context['task']['updated_at'] or task['state'] != context['task']['state']:
            return False
        pool = db.execute('SELECT * FROM mailbox_pool WHERE order_id=?', (context['mail']['id'],)).fetchone()
        if pool:
            if pool['state'] != 'leased' or pool['leased_task_id'] != task_id:
                return False
            db.execute("UPDATE mailbox_pool SET source_task_id=?,leased_task_id=NULL,state='available',proof=? WHERE order_id=?",
                       (task_id, context['digest'], context['mail']['id']))
        else:
            db.execute("INSERT INTO mailbox_pool VALUES(?,?,NULL,'available',?,?)",
                       (context['mail']['id'], task_id, context['digest'], time.time()))
        now = time.time()
        db.execute("UPDATE tasks SET state='failed',stage='phone',retryable=0,reason='mailbox_retained',updated_at=? WHERE id=?", (now, task_id))
        # Keep the original attempt and private pipeline receipt intact.
        store._event(db, task_id, None, 'failed', 'phone', 'mailbox_retained', now)
    return True


def check_mail(context, call=provider_call):
    original = json.loads(context['mail']['receipt'])['response']
    live = call(context['settings'], action='readMailbox', id=context['mail']['provider_order_id'])
    if any(live.get(k) != original.get(k) for k in ('orderId', 'email', 'service', 'domain', 'warehouse')):
        raise ResourceError('mailbox_reuse_binding_invalid')
    expiry = live.get('rentExpiresAt')
    if (live.get('status') != 'completed' or live.get('nextCodeBlocked') is not False
            or type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= time.time()):
        raise ResourceError('mailbox_reuse_expired')
    fee = live.get('nextCodeFee') or {}
    if float(fee.get('feePriceVnd') or 0) > 0 or (fee.get('freeUntil') and float(fee['freeUntil']) <= time.time()):
        raise ResourceError('mailbox_reuse_fee_required')
    return live


def acquire(store, task_id, panel_root, call=provider_call):
    # No network calls while merely displaying the pool. Check the original
    # provider account and free receiving window when this task actually runs.
    with store.connection() as db:
        own = db.execute("SELECT * FROM mailbox_pool WHERE leased_task_id=? AND state='leased'", (task_id,)).fetchone()
        rows = [dict(own)] if own else [dict(r) for r in db.execute("SELECT * FROM mailbox_pool WHERE state='available' ORDER BY created_at")]
    if not own and store.orders(task_id, 'mail'):
        return None
    for row in rows:
        try:
            context = evidence(store, row['source_task_id'], panel_root)
            if context['digest'] != row['proof']:
                raise ResourceError('mailbox_reuse_requires_readback')
            live = check_mail(context, call)
        except ResourceError as error:
            if own or error.code not in ('mailbox_reuse_expired', 'mailbox_reuse_fee_required'):
                raise
            with store.transaction() as db:
                db.execute("UPDATE mailbox_pool SET state=? WHERE order_id=? AND state='available'",
                           (error.code, row['order_id']))
            continue
        key = call(context['settings'], action='credentials', provider='otpgmail')['key']
        with store.connection() as db:
            target = db.execute('SELECT b.snapshot FROM tasks t JOIN batches b ON b.id=t.batch_id WHERE t.id=?', (task_id,)).fetchone()
        target_settings = json.loads(target['snapshot'])['resources']
        if key != call(target_settings, action='credentials', provider='otpgmail')['key']:
            if own:
                raise ResourceError('mailbox_reuse_provider_changed')
            continue
        if not own:
            with store.transaction() as db:
                if db.execute("UPDATE mailbox_pool SET state='leased',leased_task_id=? WHERE order_id=? AND state='available' AND proof=?",
                              (task_id, row['order_id'], row['proof'])).rowcount != 1:
                    raise ResourceError('mailbox_reuse_already_leased')
                db.execute('INSERT INTO mailbox_reuses VALUES(?,?,?,?,?)',
                           (task_id, row['order_id'], row['source_task_id'], row['proof'], time.time()))
                db.execute('UPDATE tasks SET retry_of=? WHERE id=?', (row['source_task_id'], task_id))
        # A missing confirmFee can never authorize a paid reopening. This free
        # action is safe to repeat after a transport failure; never rerent here.
        call(context['settings'], action='nextMailboxCode', id=context['mail']['provider_order_id'])
        return {'provider': 'otpgmail', 'order_id': context['mail']['provider_order_id'],
                'receipt': live, 'request': json.loads(context['mail']['receipt'])['request'],
                'reuse': {'sourceTask': row['source_task_id'], 'executor': context['cfg']['job_id']},
                'key': key, 'credentialFile': context['settings'].get('credentialFile', ''),
                'identity': {k: context['cfg'][k] for k in ('password', 'first', 'last', 'birthday')}}
    return None


def valid_handoff(store, cfg, previous_executor, panel_root):
    try:
        with store.connection() as db:
            row = db.execute("SELECT r.* FROM mailbox_reuses r JOIN mailbox_pool p ON p.order_id=r.order_id WHERE r.task_id=? AND p.leased_task_id=r.task_id AND p.state='leased'", (cfg.get('workbench_task'),)).fetchone()
        if row is None:
            return False
        context = evidence(store, row['source_task_id'], panel_root)
        return (context['digest'] == row['proof'] and context['cfg']['job_id'] == previous_executor
                and context['cfg']['email'].lower() == cfg['email'].lower()
                and context['cfg']['password'] == cfg['password'])
    except (ResourceError, OSError, ValueError, KeyError, TypeError):
        return False


def summary(store):
    with store.connection() as db:
        return [dict(r) for r in db.execute('SELECT p.source_task_id,p.leased_task_id,p.state FROM mailbox_pool p ORDER BY p.created_at')]
