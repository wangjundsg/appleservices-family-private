"""Two-generation, verified backups of the ledger and its referenced assets.

Restore is an offline operation: callers must stop the dashboard and all owned
executors before invoking it. Archives and manifests contain private data.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
import uuid
import zipfile

from workbench_store import Store, encode


def digest(data):
    return hashlib.sha256(data).hexdigest()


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

    def create(self):
        with exclusive_file(self.directory / '.maintenance.lock'):
            return self._create()

    def _create(self):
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
                files = {'workbench.sqlite3': database.read_bytes()}
                for row in writer.execute('SELECT path,sha256 FROM assets'):
                    content = asset_path(self.store.root, row['path']).read_bytes()
                    if digest(content) != row['sha256']:
                        raise ValueError('asset_changed_requires_snapshot')
                    files[row['path']] = content
                manifest = {'version': 1, 'files': {key: digest(value) for key, value in files.items()}}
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

    def restore(self, name, *, offline=False):
        if not offline:
            raise ValueError('offline_restore_required')
        with exclusive_file(self.directory / '.maintenance.lock'):
            if name not in self.list():
                raise ValueError('backup_not_found')
            root = self.store.root
            with tempfile.TemporaryDirectory(prefix='.restore-', dir=root.parent) as temporary:
                temporary = Path(temporary)
                staged = temporary / 'staged'
                staged.mkdir()
                # Materialize the selected generation BEFORE making the rollback
                # backup, which can rotate the selected older archive away.
                self.verify(self.directory / name, staged)
                rollback_backup = self._create()
                old = temporary / 'old'
                marker = root.parent / ('.' + root.name + '-restore.json')
                atomic_json(marker, {'version': 1, 'root': str(root), 'old': str(old),
                                     'staged': str(staged), 'rollback_backup': rollback_backup})
                os.replace(root, old)
                try:
                    os.replace(staged, root)
                    with closing(sqlite3.connect(root / 'workbench.sqlite3')) as db:
                        db.execute("UPDATE tasks SET state='needs_review',retryable=0,reason='restored_requires_readback' WHERE state='running'")
                        db.execute("UPDATE attempts SET state='needs_review' WHERE state='running'")
                        db.commit()
                        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchall():
                            raise ValueError('restore_integrity_failed')
                    # Cached OTPs are deliberately absent from the business schema.
                except BaseException:
                    if root.exists():
                        os.replace(root, temporary / 'failed')
                    os.replace(old, root)
                    marker.unlink()
                    raise
                marker.unlink()
                return {'restored': name, 'rollback_backup': rollback_backup}
