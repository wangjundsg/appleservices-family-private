"""Two-generation, verified backups of the ledger and its referenced assets.

Restore is an offline operation: callers must stop the dashboard and all owned
executors before invoking it. Archives and manifests contain private data.
"""
from contextlib import closing, contextmanager
import hashlib
import datetime as dt
import ctypes
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
import time
import uuid
import zipfile

from workbench_store import Store, encode


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inherit_private_acl(source, target):
    """Keep the protected source ACL when staging outside its directory."""
    if os.name != 'nt':
        Path(target).chmod(0o700)
        return
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    pointer = ctypes.c_void_p
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                           pointer, pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                           pointer, pointer, pointer, pointer]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [pointer]
    kernel.LocalFree.restype = pointer
    acl, descriptor = pointer(), pointer()
    if advapi.GetNamedSecurityInfoW(str(source), 1, 4, None, None, ctypes.byref(acl), None, ctypes.byref(descriptor)):
        raise ValueError('private_backup_permissions_unavailable')
    try:
        if not acl or advapi.SetNamedSecurityInfoW(str(target), 1, 4 | 0x80000000, None, None, acl, None):
            raise ValueError('private_backup_permissions_unavailable')
    finally:
        kernel.LocalFree(descriptor)


def asset_path(root, name):
    path = PurePosixPath(name)
    if (not name or '\\' in name or ':' in name or path.is_absolute()
            or '..' in path.parts or path.parts[0] != 'assets'):
        raise ValueError('invalid_asset_path')
    target = Path(root).joinpath(*path.parts)
    if not target.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError('asset_outside_root')
    current = target
    while current != Path(root):
        if current.is_symlink() or (hasattr(current, 'is_junction') and current.is_junction()):
            raise ValueError('linked_asset')
        current = current.parent
    return target


def atomic_json(path, data):
    temporary = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            stream.write(encode(data))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_file(path):
    # OS lock is released on process death; unlike a sentinel file it cannot
    # leave maintenance permanently locked after an interrupted backup.
    with path.open('a+b') as stream:
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            if path.stat().st_size == 0:
                stream.write(b'0')
                stream.flush()
                stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


class Backups:
    def __init__(self, store, directory):
        self.store, self.directory = store, Path(directory).resolve()
        if self.directory.is_relative_to(store.root) or store.root.is_relative_to(self.directory):
            raise ValueError('backup_directory_must_be_separate')
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.index = self.directory / 'manifest.json'

    def list(self):
        if not self.index.exists():
            return []
        value = json.loads(self.index.read_text(encoding='utf-8'))
        if value.get('version') != 1 or not isinstance(value.get('backups'), list) or len(value['backups']) > 2:
            raise ValueError('invalid_backup_manifest')
        for name in value['backups']:
            if not isinstance(name, str) or not name.startswith('backup-') or not name.endswith('.zip') or Path(name).name != name or '/' in name or '\\' in name:
                raise ValueError('invalid_backup_name')
        return value['backups']

    def create(self, *, live_assets=False, panel_root=None):
        with exclusive_file(self.directory / '.maintenance.lock'):
            return self._create(live_assets=live_assets, panel_root=panel_root)

    def _create(self, *, live_assets=False, panel_root=None):
        previous = self.list()
        name = 'backup-' + uuid.uuid4().hex + '.zip'
        destination = self.directory / name
        published = False
        with tempfile.TemporaryDirectory(prefix='.backup-', dir=self.directory) as temp:
            temp = Path(temp)
            database = temp / 'workbench.sqlite3'
            with self.store.transaction() as writer:
                # The writer transaction excludes ledger/asset reference changes.
                with self.store.connection() as source, closing(sqlite3.connect(database)) as target:
                    source.backup(target)
                files = {}
                for row in writer.execute('SELECT path,sha256 FROM assets'):
                    if live_assets and row['path'].startswith('assets/accounts/'):
                        continue # Re-capture identities updated since a restore.
                    content = asset_path(self.store.root, row['path']).read_bytes()
                    if digest(content) != row['sha256']:
                        raise ValueError('asset_changed_requires_snapshot')
                    files[row['path']] = content
                if live_assets:
                    from workbench_assets import capture_accounts
                    captured = capture_accounts(database, self.store.root, panel_root)
                    # The archived database owns these references. Live storage
                    # never becomes dependent on an intermediate snapshot copy.
                    files.update(captured.files)
                    with closing(sqlite3.connect(database)) as target:
                        target.execute('DELETE FROM assets')
                        target.execute('PRAGMA foreign_keys=ON')
                        target.executemany('INSERT INTO assets(path,account_id,sha256) VALUES(?,?,?)',
                                           [(key, key.split('/')[2] if key.startswith('assets/accounts/') else None, digest(value)) for key, value in files.items()])
                        target.commit()
                    captured.verify()
                files['workbench.sqlite3'] = database.read_bytes()
                manifest = {'version': 1, 'created_at': time.time(), 'live_assets': live_assets,
                            'files': {key: digest(value) for key, value in files.items()}}
                archive = temp / 'bundle.zip'
                with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as output:
                    output.writestr('manifest.json', encode(manifest))
                    for key, content in files.items():
                        output.writestr(key, content)
                self.verify(archive)
                with archive.open('r+b') as stream:
                    os.fsync(stream.fileno())
                try:
                    os.replace(archive, destination)
                    atomic_json(self.index, {'version': 1, 'backups': [name, *previous[:1]]})
                    published = True
                finally:
                    if not published:
                        destination.unlink(missing_ok=True)
        # Only prune after the new archive and generation pointer are committed.
        retained = set(self.list())
        for file in self.directory.glob('backup-*.zip'):
            if file.name not in retained:
                file.unlink()
        return name

    @staticmethod
    def verify(archive, extract_to=None):
        with zipfile.ZipFile(archive) as bundle:
            names = bundle.namelist()
            if len(names) != len(set(names)):
                raise ValueError('duplicate_backup_entry')
            manifest = json.loads(bundle.read('manifest.json'))
            if manifest.get('version') != 1 or 'workbench.sqlite3' not in manifest.get('files', {}):
                raise ValueError('invalid_backup_version')
            if set(names) != {'manifest.json', *manifest['files']}:
                raise ValueError('unlisted_backup_entry')
            with tempfile.TemporaryDirectory(prefix='workbench-verify-') as temp:
                target = Path(extract_to or temp)
                inherit_private_acl(Path(archive).parent, target)
                for name, checksum in manifest['files'].items():
                    path = target / name if name == 'workbench.sqlite3' else asset_path(target, name)
                    content = bundle.read(name)
                    if digest(content) != checksum:
                        raise ValueError('backup_checksum_mismatch')
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                db = sqlite3.connect(target / 'workbench.sqlite3')
                try:
                    if db.execute('PRAGMA user_version').fetchone()[0] != 1 or db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchall():
                        raise ValueError('backup_database_invalid')
                    references = dict(db.execute('SELECT path,sha256 FROM assets'))
                    if references != {k: v for k, v in manifest['files'].items() if k != 'workbench.sqlite3'}:
                        raise ValueError('backup_assets_mismatch')
                finally:
                    db.close()
        return manifest

    def restore(self, name, *, offline=False, registry_path=None, panel_root=None):
        if not offline:
            raise ValueError('offline_restore_required')
        with exclusive_file(self.directory / '.maintenance.lock'):
            if name not in self.list():
                raise ValueError('backup_not_found')
            root = self.store.root
            with tempfile.TemporaryDirectory(prefix='.restore-', dir=root.parent) as temporary:
                temporary = Path(temporary)
                inherit_private_acl(root, temporary)
                staged = temporary / 'staged'
                staged.mkdir()
                # Materialize the selected generation BEFORE making the rollback
                # backup, which can rotate the selected older archive away.
                selected_manifest = self.verify(self.directory / name, staged)
                registry = Path(registry_path) if registry_path else None
                if registry and registry.resolve() != (root.parent / 'accounts.json').resolve():
                    raise ValueError('invalid_registry_restore_path')
                original_registry = registry.read_bytes() if registry and registry.exists() else None
                rollback_backup = self._create(live_assets=selected_manifest.get('live_assets', False), panel_root=panel_root)
                old = temporary / 'old'
                marker = root.parent / ('.' + root.name + '-restore.json')
                atomic_json(marker, {'version': 1, 'root': str(root), 'old': str(old),
                                     'staged': str(staged), 'rollback_backup': rollback_backup})
                os.replace(root, old)
                try:
                    os.replace(staged, root)
                    with closing(sqlite3.connect(root / 'workbench.sqlite3')) as db:
                        db.execute("UPDATE tasks SET state='needs_review',retryable=0,reason='restored_requires_readback' WHERE state IN ('running','queued','waiting')")
                        db.execute("UPDATE attempts SET state='needs_review' WHERE state='running'")
                        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        if 'execution_slots' in tables:
                            db.execute('DELETE FROM execution_slots')
                        if 'gift_cards' in tables:
                            db.execute("UPDATE gift_cards SET state='needs_review',reason='restored_requires_readback' WHERE state IN ('available','bound')")
                        if 'mail_handoffs' in tables:
                            db.execute("UPDATE mail_handoffs SET state='failed',reason='restored_requires_readback' WHERE state IN ('pending','needs_review')")
                        if 'mail_handoff_items' in tables:
                            db.execute("UPDATE mail_handoff_items SET state='failed',reason='restored_requires_readback' WHERE state IN ('pending','needs_review')")
                        db.commit()
                        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchall():
                            raise ValueError('restore_integrity_failed')
                        if registry:
                            entries = []
                            for account, email, created, directory, metadata in db.execute('SELECT id,email,created_at,device_dir,metadata FROM accounts'):
                                meta = json.loads(metadata)
                                if not meta.get('archived'):
                                    entries.append({'id': account, 'apple_id': email, 'name': meta.get('name', ''),
                                                    'dir': directory, 'created_at': dt.datetime.fromtimestamp(created, dt.timezone.utc).isoformat() if created else ''})
                            atomic_json(registry, {'accounts': entries})
                    # Cached OTPs are deliberately absent from the business schema.
                except BaseException:
                    if root.exists():
                        os.replace(root, temporary / 'failed')
                    os.replace(old, root)
                    if registry:
                        if original_registry is None:
                            registry.unlink(missing_ok=True)
                        else:
                            atomic_json(registry, json.loads(original_registry))
                    marker.unlink()
                    raise
                marker.unlink()
                return {'restored': name, 'rollback_backup': rollback_backup}
