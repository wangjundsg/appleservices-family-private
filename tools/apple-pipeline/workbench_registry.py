"""One-way registry ownership transfer after a complete verified backup."""
import datetime as dt
import json
import time

from workbench_store import encode


def read_registry(store):
    active = bool(store.maintenance('registry'))
    entries = []
    if active:
        for row in store.accounts():
            entries.append({'id': row['id'], 'apple_id': row['email'], 'dir': row['device_dir'],
                            'name': row['metadata'].get('name', ''),
                            'created_at': dt.datetime.fromtimestamp(row['created_at'], dt.timezone.utc).isoformat() if row['created_at'] else ''})
    return {'active': active, 'accounts': entries}


def write_registry(store, entries):
    if not store.maintenance('registry'):
        raise ValueError('registry_migration_required')
    ids = [row['id'] for row in entries]
    if len(ids) != len(set(ids)) or any(not row.get('apple_id') or not row.get('dir') for row in entries):
        raise ValueError('registry_identity_required')
    with store.transaction() as db:
        for row in entries:
            old = db.execute('SELECT * FROM accounts WHERE id=?', (row['id'],)).fetchone()
            if old:
                if old['email'].casefold() != row['apple_id'].casefold() or old['device_dir'] != row['dir']:
                    raise ValueError('account_identity_conflict')
                metadata = {**json.loads(old['metadata']), 'name': row.get('name', ''), 'archived': False}
                db.execute('UPDATE accounts SET metadata=? WHERE id=?', (encode(metadata), row['id']))
            else:
                created = dt.datetime.fromisoformat(row['created_at'].replace('Z', '+00:00')).timestamp() if row.get('created_at') else 0
                db.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?,?)',
                           (row['id'], row['apple_id'], '', '', created, row['dir'], encode({'name': row.get('name', '')})))
        for row in db.execute('SELECT id,metadata FROM accounts').fetchall():
            if row['id'] not in ids:
                metadata = {**json.loads(row['metadata']), 'archived': True}
                db.execute('UPDATE accounts SET metadata=? WHERE id=?', (encode(metadata), row['id']))
    return {'ok': True}


def migrate_registry(store, expected, panel_root=None):
    if store.maintenance('registry'):
        return {'active': True}
    # The dashboard holds accountsMu across this operation. No roster writer
    # can race the capture and ownership transfer within this service.
    rows = store.accounts()
    identity = lambda row: (row['id'], row['email'].casefold(), row['device_dir'])
    wanted = [(r['id'], r['apple_id'].casefold(), r['dir']) for r in expected]
    if any(not r.get('apple_id') for r in expected) or sorted(map(identity, rows)) != sorted(wanted):
        raise ValueError('registry_import_incomplete')
    from workbench_maintenance import create_backup
    backup = create_backup(store, panel_root)
    store.maintenance('registry', {'version': 1, 'at': time.time(), 'backup': backup['backups'][0]['id']})
    return {'active': True}
