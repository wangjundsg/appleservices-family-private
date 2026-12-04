import tempfile
import unittest

from workbench_cli import dispatch
from workbench_store import Store


class EnsureCredentialsTests(unittest.TestCase):
    def test_private_fill_preserves_current_credentials_metadata_and_identity(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            store.account('fixture', 'existing@example.test', '', 'CN', '/fixture', {'paused': True})
            request = {'operation': 'ensure_account_credentials', 'id': 'fixture',
                       'email': 'EXISTING@example.test', 'password': 'fixture-password', 'device_dir': '/fixture'}
            self.assertEqual({'ok': True}, dispatch(store, request))
            self.assertEqual({'ok': True}, dispatch(store, {**request, 'password': 'stale-host-password'}))
            row = store.accounts()[0]
            self.assertEqual('fixture-password', row['password'])
            self.assertEqual('CN', row['region'])
            self.assertEqual({'paused': True}, row['metadata'])
            for conflict in ({'email': 'other@example.test'}, {'device_dir': '/other'}):
                with self.assertRaisesRegex(ValueError, 'account_identity_conflict'):
                    dispatch(store, {**request, **conflict})
            dispatch(store, {**request, 'id': 'new', 'email': 'new@example.test', 'device_dir': '/new'})
            created = next(row for row in store.accounts() if row['id'] == 'new')
            self.assertEqual('', created['region'])
            self.assertEqual({}, created['metadata'])

    def test_active_task_blocks_authentication_but_finished_task_does_not(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            store.account('fixture', 'existing@example.test', '', '', '/fixture')
            query = {'operation': 'ensure_account_busy', 'id': 'fixture'}
            self.assertEqual({'busy': False}, dispatch(store, query))
            batch = store.create_batch('fixture-existing-task', 'activate', 1, {}, ['fixture'])
            self.assertEqual({'busy': True}, dispatch(store, query))
            with store.transaction() as db:
                db.execute("UPDATE tasks SET state='succeeded' WHERE batch_id=?", (batch,))
            self.assertEqual({'busy': False}, dispatch(store, query))


if __name__ == '__main__':
    unittest.main()
