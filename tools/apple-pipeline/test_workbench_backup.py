import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from workbench_store import Store
from workbench_backup import Backups, asset_path


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'data')
        self.backups = Backups(self.store, self.root / 'backups')
        path = self.store.root / 'assets' / 'device.json'
        path.parent.mkdir()
        path.write_bytes(b'{"identity":"synthetic-device"}')
        with self.store.transaction() as db:
            db.execute('INSERT INTO assets VALUES(?,NULL,?)', ('assets/device.json', hashlib.sha256(path.read_bytes()).hexdigest()))
        self.store.create_batch('test-key-1', 'create', 1, {'region': 'US'})

    def test_all_backup_kinds_share_two_generations(self):
        names = [self.backups.create() for _ in range(4)]
        self.assertEqual([names[3], names[2]], self.backups.list())
        self.assertEqual(set(names[2:]), {p.name for p in self.backups.directory.glob('*.zip')})
        self.assertFalse(list(self.backups.directory.glob('.backup-*')))

    def test_failed_verification_preserves_two_backups(self):
        self.backups.create()
        self.backups.create()
        before = {p.name: p.read_bytes() for p in self.backups.directory.glob('*.zip')}
        with patch.object(self.backups, 'verify', side_effect=ValueError('injected')):
            with self.assertRaisesRegex(ValueError, 'injected'):
                self.backups.create()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.backups.directory.glob('*.zip')})

    def test_failed_publication_preserves_two_backups(self):
        self.backups.create()
        self.backups.create()
        before = self.backups.list()
        with patch('workbench_backup.atomic_json', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                self.backups.create()
        self.assertEqual(before, self.backups.list())
        self.assertEqual(2, len(list(self.backups.directory.glob('*.zip'))))

    def test_restore_previous_survives_rotation_and_keeps_rollback(self):
        selected = self.backups.create()
        self.store.create_batch('test-key-2', 'create', 1, {})
        self.backups.create()
        self.store.create_batch('test-key-3', 'create', 1, {})
        result = self.backups.restore(selected, offline=True)
        self.assertEqual(1, len(self.store.batches()))
        self.assertTrue(self.store.integrity())
        self.assertEqual(b'{"identity":"synthetic-device"}', (self.store.root / 'assets' / 'device.json').read_bytes())
        self.assertEqual(2, len(self.backups.list()))
        self.assertIn(result['rollback_backup'], self.backups.list())
        self.backups.restore(result['rollback_backup'], offline=True)
        self.assertEqual(3, len(self.store.batches()))

    def test_restore_marks_inflight_work_for_review(self):
        self.store.claim()
        name = self.backups.create()
        with self.assertRaisesRegex(ValueError, 'offline_restore_required'):
            self.backups.restore(name)
        self.backups.restore(name, offline=True)
        self.assertEqual('needs_review', self.store.batches()[0]['tasks'][0]['state'])
        with self.store.connection() as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM execution_slots').fetchone()[0])

    def test_mutated_asset_fails_without_losing_previous(self):
        before = self.backups.create()
        (self.store.root / 'assets' / 'device.json').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'asset_changed_requires_snapshot'):
            self.backups.create()
        self.assertEqual([before], self.backups.list())

    def test_path_traversal_is_rejected(self):
        for name in ('../outside', 'assets/../../outside', 'assets\\outside', 'C:/outside', '/assets/outside'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                asset_path(self.store.root, name)

    def test_tampered_archive_rejected(self):
        name = self.backups.create()
        path = self.backups.directory / name
        with zipfile.ZipFile(path) as bundle:
            files = {n: bundle.read(n) for n in bundle.namelist()}
        files['assets/device.json'] = b'changed'
        with zipfile.ZipFile(path, 'w') as bundle:
            for key, value in files.items():
                bundle.writestr(key, value)
        with self.assertRaisesRegex(ValueError, 'backup_checksum_mismatch'):
            self.backups.restore(name, offline=True)
        self.assertEqual(1, len(self.store.batches()))


if __name__ == '__main__':
    unittest.main()
