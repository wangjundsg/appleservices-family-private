"""Read-only receipts for the existing local 8788 bridge; never writes its DB."""
from pathlib import Path
import sqlite3
import time
import json
import re

from workbench_commerce import handoffs, handoff_result


def interface_result(role, session, recovery):
    """Only confirmed channel sessions count; a queued login is not a receipt."""
    if role not in ('organizer', 'member'):
        return 'failed', 'handoff_role_unconfirmed'
    states = {s.get('kind'): s for s in session.get('login_states', []) if isinstance(s, dict)}
    for channel in (('icloud_web', 'apple_account') if role == 'organizer' else ('icloud_web',)):
        state = states.get(channel, {})
        if (state.get('last_check_ok') is True and state.get('cookies') and not state.get('last_error_code')
                and (channel == 'icloud_web' or state.get('scnt'))):
            continue
        record = recovery.get(channel, {})
        phase = record.get('phase', '')
        code = record.get('last_error_code', '')
        http = re.search(r'HTTP ([1-5][0-9]{2})', record.get('last_error', ''))
        detail = 'http_'+http[1] if http else code if re.fullmatch(r'[a-z0-9_]{1,80}', code) else 'not_ready'
        if phase in ('waiting_verification', 'waiting_terms'):
            detail = phase
        result = 'failed' if phase in ('blocked', 'waiting_verification', 'waiting_terms', 'creation_paused') else 'pending'
        return result, 'handoff_'+channel+'_'+detail
    return 'imported', 'handoff_interfaces_ready'


def reconcile(store):
    filename = (store.profile() or {}).get('handoff', {}).get('databasePath', '')
    pending = handoffs(store)
    if not filename:
        for row in pending:
            if row['state'] in ('pending','needs_review'):
                handoff_result(store, row['account_id'], 'failed', 'handoff_database_required')
        return {'checked': 0}
    try:
        remote = sqlite3.connect(Path(filename).resolve().as_uri()+'?mode=ro', uri=True, timeout=2)
        try:
            remote.execute('PRAGMA query_only=ON')
            bindings = remote.execute("SELECT json_extract(r.data_json,'$.workspace_id'),"
                "json_extract(r.data_json,'$.apple_id'),a.id,json_extract(a.data_json,'$.apple_id'),json_extract(r.data_json,'$.family_role') "
                "FROM runtime_states r JOIN apple_accounts a ON a.id=json_extract(r.data_json,'$.account_id') "
                "WHERE r.id LIKE 'device-source:%'").fetchall()
            sessions = {}
            for raw, in remote.execute('SELECT data_json FROM icloud_sessions'):
                session = json.loads(raw)
                sessions[session.get('account_id')] = session
            recoveries = {}
            for key, raw in remote.execute("SELECT id,data_json FROM runtime_states WHERE id LIKE 'apple-recovery:%' OR id LIKE 'icloud-web-recovery:%'"):
                record = json.loads(raw)
                channel = 'icloud_web' if key.startswith('icloud-web-recovery:') else 'apple_account'
                recoveries.setdefault(record.get('account_id'), {})[channel] = record
        finally:
            remote.close()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        for row in pending:
            if row['state'] in ('pending','needs_review'):
                handoff_result(store, row['account_id'], 'needs_review', 'handoff_readback_unavailable')
        return {'checked': 0}
    # Reflect already imported legacy accounts without authorizing new exports.
    with store.transaction() as db:
        for workspace, email, remote_id, actual_email, role in bindings:
            if not workspace or not email or not actual_email or email.lower() != actual_email.lower():
                continue
            if db.execute('SELECT 1 FROM accounts WHERE id=? AND email=? COLLATE NOCASE', (workspace, email)).fetchone():
                db.execute("INSERT OR IGNORE INTO mail_handoffs(account_id,request_key,state,remote_id,reason,authorized_at,checked_at) "
                    "VALUES(?,'legacy-observed','failed',?,'handoff_binding_only',0,?)", (workspace, remote_id, time.time()))
    for row in handoffs(store):
        matches = [b for b in bindings if b[0] == row['account_id'] and b[1] and b[3]
                   and b[1].lower() == row['email'].lower() == b[3].lower()]
        with store.connection() as db:
            metadata = db.execute('SELECT metadata FROM accounts WHERE id=?', (row['account_id'],)).fetchone()
        expected_role = json.loads(metadata[0]).get('familyRole') if metadata else None
        role = expected_role if expected_role in ('organizer','member') else matches[0][4] if len(matches) == 1 else None
        role_ready = len(matches) == 1 and role in ('organizer','member') and matches[0][4] == role
        if len(matches) == 1 and role_ready:
            # A completed login receipt survives later keepalive failures; old
            # binding-only successes have no such receipt and must be corrected.
            if row['state'] == 'imported' and row['reason'] == 'handoff_interfaces_ready':
                continue
            session = sessions.get(matches[0][2], {})
            if session.get('apple_id', '').lower() != row['email'].lower():
                session = {}
            recovery = recoveries.get(matches[0][2], {})
            state, reason = interface_result(role, session, recovery)
            if state == 'pending' and not any(r.get('phase') in ('scheduled','logging_in') for r in recovery.values()) and time.time()-row['authorized_at'] > 180:
                state = 'failed'
            handoff_result(store, row['account_id'], state, reason, matches[0][2])
        elif row['state'] == 'imported' and not matches:
            handoff_result(store, row['account_id'], 'failed', 'handoff_remote_binding_missing')
        elif time.time()-row['authorized_at'] > 180:
            handoff_result(store, row['account_id'], 'failed', 'handoff_waiting_remote' if not matches else 'handoff_role_unconfirmed')
    return {'checked': len(pending)}
