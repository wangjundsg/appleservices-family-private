import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from workbench_assets import Capture
from workbench_backup import Backups
from workbench_store import Store
from workbench_maintenance import restore_backup, require_workers_stopped
from workbench_backup import exclusive_file
from workbench_registry import migrate_registry, read_registry, write_registry


class AssetBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'workbench')
        self.device = self.root / 'accounts' / 'fixture'
        self.device.mkdir(parents=True)
        (self.device / 'native-adi').mkdir()
        for name in ('device.json', 'session.json', 'icloud-accepted.json', 'native-adi/hw_info.plist'):
            (self.device / name).write_text('synthetic identity', encoding='utf-8')
        for name in ('daemon.err.log', 'control.json', 'runtime.json'):
            (self.device / name).write_text('must not restore', encoding='utf-8')
        self.store.account('fixture', 'fixture@example.test', 'synthetic password', 'US', str(self.device), {'name': 'fixture'})
        self.backups = Backups(self.store, self.root / 'backups')

    def test_complete_assets_restore_and_rollback_with_two_generations(self):
        original = self.backups.create(live_assets=True)
        with zipfile.ZipFile(self.backups.directory / original) as bundle:
            self.assertIn('assets/accounts/fixture/native-adi/hw_info.plist', bundle.namelist())
            self.assertFalse(any(name.endswith(('control.json', 'runtime.json', '.log')) for name in bundle.namelist()))
        (self.device / 'device.json').write_text('updated identity', encoding='utf-8')
        self.backups.create(live_assets=True)
        result = self.backups.restore(original, offline=True, registry_path=self.root / 'accounts.json')
        account = self.store.accounts()[0]
        self.assertEqual('synthetic identity', (Path(account['device_dir']) / 'device.json').read_text())
        self.assertEqual('updated identity', (self.device / 'device.json').read_text())
        self.assertEqual(account['device_dir'], json.loads((self.root / 'accounts.json').read_text())['accounts'][0]['dir'])
        self.assertEqual(2, len(self.backups.list()))
        self.backups.restore(result['rollback_backup'], offline=True, registry_path=self.root / 'accounts.json')
        self.assertEqual('updated identity', (Path(self.store.accounts()[0]['device_dir']) / 'device.json').read_text())
        self.assertTrue(self.store.integrity())
        (Path(self.store.accounts()[0]['device_dir']) / 'device.json').write_text('renewed identity')
        self.backups.create(live_assets=True)
        self.assertEqual(2, len(self.backups.list()))

    def test_mutating_live_assets_keeps_both_original_generations(self):
        self.backups.create(live_assets=True)
        self.backups.create(live_assets=True)
        before = self.backups.list()
        verify = Capture.verify
        def mutate(capture):
            (self.device / 'session.json').write_text('changed', encoding='utf-8')
            return verify(capture)
        with patch.object(Capture, 'verify', mutate):
            with self.assertRaisesRegex(ValueError, 'asset_changed_during_backup'):
                self.backups.create(live_assets=True)
        self.assertEqual(before, self.backups.list())
        self.assertEqual(2, len(list(self.backups.directory.glob('*.zip'))))

    def test_added_file_invalidates_capture(self):
        capture = Capture()
        capture.add(self.device, 'assets/fixture', {'device.json', 'family-ready.json'})
        (self.device / 'family-ready.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'asset_inventory_changed_during_backup'):
            capture.verify()

    def test_restore_refuses_active_service_and_worker(self):
        name = self.backups.create(live_assets=True)
        # Production uses the fixed sibling directory.
        with exclusive_file(self.root / '.workbench-scheduler.lock'):
            with self.assertRaises(OSError):
                restore_backup(self.store, name)
        (self.device / 'runtime.json').write_text('{"pid":123}')
        with patch('workbench_maintenance.pid_alive', return_value=True):
            with self.assertRaisesRegex(ValueError, 'stop_account_workers_before_restore'):
                require_workers_stopped(self.store)
            self.store.account('fixture', 'fixture@example.test', '', 'US', str(self.device), {'archived': True})
            self.assertEqual([], self.store.accounts())
            with self.assertRaisesRegex(ValueError, 'stop_account_workers_before_restore'):
                require_workers_stopped(self.store)

    def test_backup_after_restore_keeps_captured_executor_receipt(self):
        executor = 'reg-20261129-' + 'a' * 16
        self.store.create_batch('fixture-create', 'create', 1, {})
        task = self.store.claim()
        self.store.bind_task(task['id'], executor_id=executor, account_id='fixture')
        jobs = self.root / 'jobs'
        folder = jobs / executor
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text('{"fixture":"original"}')
        original = self.backups.create(live_assets=True, panel_root=jobs)
        (folder / 'result.json').write_text('{"fixture":"newer leftover"}')
        self.backups.restore(original, offline=True, panel_root=jobs)
        repeated = self.backups.create(live_assets=True, panel_root=jobs)
        with zipfile.ZipFile(self.backups.directory / repeated) as bundle:
            self.assertEqual(b'{"fixture":"original"}', bundle.read('assets/executors/' + executor + '/result.json'))

    def test_legacy_account_receipt_is_backed_up_without_a_new_task(self):
        executor = 'reg-20261129-' + 'b' * 16
        self.store.account('fixture', 'fixture@example.test', '', 'US', str(self.device), {'registrationTask': executor})
        jobs = self.root / 'jobs'
        folder = jobs / executor
        folder.mkdir(parents=True)
        (folder / 'input.json').write_text('{"fixture":"legacy receipt"}')
        name = self.backups.create(live_assets=True, panel_root=jobs)
        with zipfile.ZipFile(self.backups.directory / name) as bundle:
            self.assertEqual(b'{"fixture":"legacy receipt"}', bundle.read('assets/executors/' + executor + '/input.json'))
        self.assertEqual([], self.store.batches())

    def test_registry_transfer_requires_backup_and_preserves_archived_identity(self):
        expected = [{'id': 'fixture', 'apple_id': 'fixture@example.test', 'dir': str(self.device)}]
        with patch('workbench_maintenance.create_backup', side_effect=ValueError('injected')):
            with self.assertRaisesRegex(ValueError, 'injected'):
                migrate_registry(self.store, expected)
        self.assertFalse(read_registry(self.store)['active'])
        migrate_registry(self.store, expected)
        self.assertTrue(read_registry(self.store)['active'])
        write_registry(self.store, [])
        self.assertEqual([], read_registry(self.store)['accounts'])
        self.assertTrue((self.device / 'device.json').exists())
        write_registry(self.store, expected)
        self.assertEqual('fixture', read_registry(self.store)['accounts'][0]['id'])


if __name__ == '__main__':
    unittest.main()
