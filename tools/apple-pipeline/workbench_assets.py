"""Capture private executor assets without browser profiles, live OTPs or logs.

The two reads span a common stable interval: any content, inode or timestamp
change, or added/removed file, rejects this generation before publication.
"""
import json
from pathlib import Path
import re
import sqlite3

from workbench_store import encode


ACCOUNT_FILES = {'device.json', 'session.json', 'icloud-accepted.json',
                 'bridge-credential.dpapi', 'account-guard.json',
                 'registration-origin.json', 'family-ready.json',
                 'family-status.json', 'storage-status.json', 'storage-plans.json'}
JOB_FILES = {'request.json', 'input.json', 'result.json', 'state.json',
             'panel.json', 'otpgmail-order.json', 'handoff-actions.json',
             'sms-policy.json', 'sms-order.json', 'request-hash.json',
             'icloud-web-session.json'}


def plain_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise ValueError('linked_asset')
    return path


def inventory(directory, names, trees=()):
    root = plain_path(directory)
    if not root.is_dir():
        raise ValueError('account_asset_directory_missing')
    result = {}
    for name in names:
        path = plain_path(root / name)
        if path.is_file():
            result[name] = path
    for name in trees:
        tree = plain_path(root / name)
        if tree.exists():
            for path in tree.rglob('*'):
                plain_path(path)
                if path.is_file() and path.suffix.lower() not in ('.log', '.tmp', '.lock', '.private'):
                    result[path.relative_to(root).as_posix()] = path
    return result


def read_stable(path):
    before = path.stat()
    if before.st_size > 64 << 20:
        raise ValueError('asset_size_requires_review')
    content = path.read_bytes()
    after = path.stat()
    signature = lambda stat: (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if signature(before) != signature(after):
        raise ValueError('asset_changed_during_backup')
    return content, signature(after)


class Capture:
    def __init__(self):
        self.groups, self.reads, self.files = [], {}, {}

    def add(self, source, destination, names, trees=()):
        listed = inventory(source, names, trees)
        self.groups.append((source, names, trees, listed))
        for name, path in listed.items():
            content, signature = read_stable(path)
            self.reads[path] = (content, signature)
            self.files[destination + '/' + name] = content

    def verify(self):
        # Inventory first, then re-read all files. No source writes are performed.
        for source, names, trees, listed in self.groups:
            if inventory(source, names, trees) != listed:
                raise ValueError('asset_inventory_changed_during_backup')
        for path, original in self.reads.items():
            if read_stable(path) != original:
                raise ValueError('asset_changed_during_backup')


def capture_accounts(database, restore_root, panel_root=None):
    capture = Capture()
    db = sqlite3.connect(database)
    try:
        executors = {row[0] for row in db.execute('SELECT executor_id FROM tasks WHERE executor_id IS NOT NULL')}
        rows = db.execute('SELECT id,device_dir,metadata FROM accounts').fetchall()
        for account, directory, metadata in rows:
            if not re.fullmatch(r'[a-zA-Z0-9._-]{1,100}', account) or account in ('.', '..'):
                raise ValueError('invalid_account_asset_id')
            target = 'assets/accounts/' + account
            capture.add(directory, target, ACCOUNT_FILES, ('native-adi', 'gift-card-attempts', 'workbench-commerce'))
            legacy_executor = json.loads(metadata).get('registrationTask')
            if legacy_executor:
                executors.add(legacy_executor)
            # A restored ledger uses its own captured identity. Old live
            # directories remain untouched and cannot accidentally be resumed.
            db.execute('UPDATE accounts SET device_dir=? WHERE id=?',
                       (str(Path(restore_root) / target), account))
        if panel_root:
            for executor in sorted(executors):
                if not re.fullmatch(r'reg-\d{8}-[a-f0-9]{16}', executor):
                    raise ValueError('invalid_executor_asset_id')
                source = Path(panel_root) / executor
                restored = Path(restore_root) / 'assets' / 'executors' / executor
                if restored.exists():
                    source = restored
                if source.exists():
                    capture.add(source, 'assets/executors/' + executor, JOB_FILES)
            # Shared deduplication and SMS request counters are evidence, not
            # fresh OTPs. Restore keeps tasks paused for explicit readback.
            for name in ('budgets', 'accounts', 'numbers'):
                source = Path(panel_root) / name
                restored = Path(restore_root) / 'assets' / 'executor-guards' / name
                if restored.exists():
                    source = restored
                if source.exists():
                    capture.add(source.parent, 'assets/executor-guards', set(), (name,))
        # Native credential files referenced by configuration are included once.
        for version, encoded in db.execute('SELECT version,profile FROM configuration').fetchall():
            profile = json.loads(encoded)
            credential = profile.get('resources', {}).get('credentialFile')
            if credential:
                path = plain_path(credential)
                if path.is_file():
                    name = 'assets/config/credential-' + str(version) + path.suffix
                    content, signature = read_stable(path)
                    capture.reads[path] = (content, signature)
                    capture.files[name] = content
                    profile['resources']['credentialFile'] = str(Path(restore_root) / name)
                    db.execute('UPDATE configuration SET profile=? WHERE version=?', (encode(profile), version))
                else:
                    raise ValueError('configured_credential_file_missing')
        db.commit()
    finally:
        db.close()
    return capture
