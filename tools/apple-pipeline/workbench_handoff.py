"""Read-only receipts for the existing local 8788 bridge; never writes its DB."""
from pathlib import Path
import sqlite3
import time
import json

from workbench_commerce import handoffs, handoff_result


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
        finally:
            remote.close()
    except (OSError, sqlite3.Error):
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
                    "VALUES(?,'legacy-observed','imported',?,'handoff_binding_confirmed',0,?)", (workspace, remote_id, time.time()))
    for row in pending:
        matches = [b for b in bindings if b[0] == row['account_id'] and b[1] and b[3]
                   and b[1].lower() == row['email'].lower() == b[3].lower()]
        with store.connection() as db:
            metadata = db.execute('SELECT metadata FROM accounts WHERE id=?', (row['account_id'],)).fetchone()
        expected_role = json.loads(metadata[0]).get('familyRole') if metadata else None
        role_ready = expected_role not in ('organizer','member') or (len(matches) == 1 and matches[0][4] == expected_role)
        if len(matches) == 1 and role_ready:
            handoff_result(store, row['account_id'], 'imported', 'handoff_binding_confirmed', matches[0][2])
        elif row['state'] == 'imported' and not matches:
            handoff_result(store, row['account_id'], 'failed', 'handoff_remote_binding_missing')
        elif row['state'] in ('pending','needs_review') and time.time()-row['authorized_at'] > 180:
            handoff_result(store, row['account_id'], 'failed', 'handoff_waiting_remote' if role_ready else 'handoff_role_unconfirmed')
    return {'checked': len(pending)}
