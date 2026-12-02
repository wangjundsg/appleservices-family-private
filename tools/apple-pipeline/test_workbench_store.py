import concurrent.futures
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from workbench_store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')

    def batch(self, key='request-1', count=2, snapshot=None):
        return self.store.create_batch(key, 'create', count, snapshot or {'browser': 'local', 'countries': ['PT', 'US']})

    def test_idempotent_request_conflict_and_snapshot(self):
        batch = self.batch()
        self.assertEqual(batch, self.batch())
        with self.assertRaisesRegex(ValueError, 'idempotency_conflict'):
            self.batch(count=3)
        self.store.save_profile({'countries': ['US']})
        self.assertEqual(batch, self.batch(snapshot={'countries': ['US']}))
        self.assertEqual(['PT', 'US'], self.store.batches()[0]['snapshot']['countries'])
        self.assertEqual(2, len(self.store.batches()[0]['tasks']))

    def test_concurrent_claims_are_serial(self):
        self.batch(count=10)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            claimed = list(pool.map(lambda _: self.store.claim(), range(8)))
        self.assertEqual(1, sum(row is not None for row in claimed))
        claimed = next(row for row in claimed if row)
        self.store.finish(claimed['id'], claimed['attempt_id'], 'succeeded')
        self.assertIsNotNone(self.store.claim())

    def test_attempt_identity_and_retry_keep_task(self):
        self.batch(count=1)
        first = self.store.claim()
        self.store.finish(first['id'], first['attempt_id'], 'failed', reason='page_load_failed', retryable=True)
        self.store.retry(first['id'])
        second = self.store.claim()
        self.assertEqual(first['id'], second['id'])
        self.assertNotEqual(first['attempt_id'], second['attempt_id'])
        with self.assertRaisesRegex(ValueError, 'attempt_not_running'):
            self.store.finish(first['id'], first['attempt_id'], 'succeeded')
        self.store.finish(second['id'], second['attempt_id'], 'succeeded')
        with self.assertRaisesRegex(ValueError, 'task_not_retryable'):
            self.store.retry(second['id'])

    def test_stop_only_queued_and_counts_match(self):
        batch = self.batch()
        first = self.store.claim()
        self.store.stop(batch)
        self.store.finish(first['id'], first['attempt_id'], 'succeeded')
        result = self.store.batches()[0]
        self.assertEqual(1, result['counts']['succeeded'])
        self.assertEqual(1, result['counts']['stopped'])
        self.assertEqual(2, sum(result['counts'].values()))
        self.assertIsNone(self.store.claim())

    def test_restart_requires_readback(self):
        self.batch()
        task = self.store.claim()
        self.store.recover_interrupted()
        self.assertEqual('needs_review', self.store.batches()[0]['tasks'][0]['state'])
        with self.assertRaisesRegex(ValueError, 'task_not_retryable'):
            self.store.retry(task['id'])

    def test_unknown_order_prevents_another_purchase(self):
        self.batch()
        task = self.store.claim()
        intent = self.store.order_intent(task['id'], 'otpgmail', 'mail', 'original-intent', 'VND')
        self.assertEqual(intent, self.store.order_intent(task['id'], 'otpgmail', 'mail', 'original-intent', 'VND'))
        with self.assertRaisesRegex(ValueError, 'existing_order_requires_readback'):
            self.store.order_intent(task['id'], 'otpgmail', 'mail', 'another-intent', 'VND')
        self.store.finish(task['id'], task['attempt_id'], 'failed', retryable=True)
        with self.assertRaisesRegex(ValueError, 'order_readback_required'):
            self.store.retry(task['id'])

    def test_provider_order_cannot_belong_to_two_tasks(self):
        self.batch()
        first = self.store.claim()
        self.store.order_intent(first['id'], 'hero', 'phone', 'first', 'USD')
        self.store.bind_order('first', 'provider-order', 'ready', 10, {'phone': 'synthetic'})
        self.store.finish(first['id'], first['attempt_id'], 'succeeded')
        second = self.store.claim()
        self.store.order_intent(second['id'], 'hero', 'phone', 'second', 'USD')
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.bind_order('second', 'provider-order', 'ready', 10, {})
        self.assertTrue(self.store.integrity())

    def test_review_order_prevents_retry_even_with_retryable_task(self):
        self.batch(count=1)
        task=self.store.claim()
        self.store.order_intent(task['id'],'hero','phone','review-order','USD')
        self.store.record_order('review-order','needs_review',{'fixture':True},provider_order_id='fixture-order')
        self.store.finish(task['id'],task['attempt_id'],'failed',retryable=True)
        with self.assertRaisesRegex(ValueError,'order_readback_required'):
            self.store.retry(task['id'])
        self.assertIsNone(self.store.claim())

    def test_unknown_family_operation_is_not_replayed(self):
        self.batch(count=1)
        task = self.store.claim()['id']
        self.assertFalse(self.store.begin_operation(task, 'family-create')['existing'])
        with self.assertRaisesRegex(ValueError, 'operation_requires_readback'):
            self.store.begin_operation(task, 'family-create')
        self.store.finish_operation(task, 'family-create', {'ok': True})
        self.assertTrue(self.store.begin_operation(task, 'family-create')['existing'])

    def test_waiting_resume_reads_bound_order_and_rejects_ambiguity(self):
        self.batch(count=1)
        task = self.store.claim()
        self.store.order_intent(task['id'], 'otpgmail', 'phone', 'pending-key', 'VND')
        self.store.record_order('pending-key', 'pending', {}, 'original-order')
        self.store.finish(task['id'], task['attempt_id'], 'waiting', reason='phone_order_pending')
        self.store.continue_waiting(task['id'])
        second = self.store.claim()
        self.assertEqual(task['id'], second['id'])
        self.assertEqual('original-order', self.store.orders(task['id'])[0]['provider_order_id'])
        self.store.record_order('pending-key', 'unknown', {})
        self.store.finish(task['id'], second['attempt_id'], 'waiting', reason='phone_order_pending')
        with self.assertRaisesRegex(ValueError, 'order_readback_required'):
            self.store.continue_waiting(task['id'])

    def test_import_preserves_other_regions_and_never_converts(self):
        self.store.account('fixture', 'fixture@example.test', 'synthetic', '', 'device-fixture')
        self.store.account('fixture', 'fixture@example.test', '', 'JP', 'device-fixture')
        self.assertEqual('JP', self.store.accounts()[0]['region'])
        with self.assertRaisesRegex(ValueError, 'account_region_conflict'):
            self.store.account('fixture', 'fixture@example.test', '', 'US', 'device-fixture')

    def test_linked_activation_reconciles_only_its_original_account_task(self):
        self.store.account('fixture', 'fixture@example.test', 'synthetic', 'US', 'device-fixture')
        self.batch(count=1)
        original = self.store.claim()
        self.store.bind_task(original['id'], account_id='fixture')
        self.store.finish(original['id'], original['attempt_id'], 'needs_review', reason='panel_activation_nac_failed')
        self.store.create_batch('activation-recovery', 'activate', 1, {}, ['fixture'])
        recovery = self.store.claim()
        self.assertEqual(original['id'], recovery['retry_of'])
        self.store.finish(recovery['id'], recovery['attempt_id'], 'succeeded', 'verify', 'online_confirmed')
        self.assertTrue(all(b['counts']['succeeded'] == 1 for b in self.store.batches()))
        self.assertEqual([], self.store.orders(recovery['id']))

    def test_details_do_not_expose_provider_receipts(self):
        self.store.account('fixture', 'fixture@example.test', 'synthetic', 'US', 'device-fixture')
        self.store.create_batch('verify-fixture', 'verify', 1, {}, ['fixture'])
        task = self.store.claim()
        self.store.order_intent(task['id'], 'otpgmail', 'mail', 'synthetic-order-key', 'VND')
        self.store.record_order('synthetic-order-key', 'ready', {'token':'must-stay-private','otp':'123456'}, 'synthetic-order', 1234)
        self.store.finish(task['id'], task['attempt_id'], 'succeeded', 'verify', 'online_confirmed')
        detail = self.store.account_details('fixture')
        self.assertEqual(1234, detail['orders'][0]['amount_minor'])
        self.assertNotIn('must-stay-private', json.dumps(detail))
        self.assertNotIn('123456', json.dumps(detail))
        self.assertEqual('online_confirmed', self.store.accounts()[0]['metadata']['lastVerification']['reason'])

    def test_family_groups_and_remainder_are_persistent(self):
        accounts = [f'account-{n}' for n in range(8)]
        with self.store.transaction() as db:
            for n, account in enumerate(accounts):
                db.execute('INSERT INTO accounts(id,email,password,region,created_at,device_dir) VALUES(?,?,?,?,?,?)',
                           (account, f'fixture{n}@example.test', 'synthetic', 'US', 1, f'assets/{account}'))
        self.store.create_batch('family-key', 'family', 8, {}, accounts)
        result = self.store.batches()[0]
        self.assertEqual(6, result['counts']['queued'])
        self.assertEqual(2, result['counts']['waiting'])
        with self.store.connection() as db:
            self.assertEqual(2, db.execute("SELECT count(*) FROM family_members WHERE role='organizer'").fetchone()[0])
            self.assertEqual(8, db.execute('SELECT count(*) FROM family_members').fetchone()[0])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_batch('duplicate-family-key', 'family', 8, {}, accounts)
        self.assertEqual(1, len(self.store.batches()))

    def test_later_selection_completes_partial_family_without_replacing_tasks(self):
        accounts = [f'fixture-{n}' for n in range(6)]
        for account in accounts:
            self.store.account(account, account+'@example.test', 'synthetic', 'US', account)
        first = self.store.create_batch('family-first', 'family', 2, {'version': 1}, accounts[:2])
        old = self.store.batches()[0]['tasks']
        self.store.create_batch('family-second', 'family', 4, {'version': 2}, accounts[2:])
        family = self.store.families()[0]
        self.assertEqual(6, len(family['members']))
        self.assertEqual(1, sum(m['role'] == 'organizer' for m in family['members']))
        restored = next(b for b in self.store.batches() if b['id'] == first)
        self.assertEqual([t['id'] for t in old], [t['id'] for t in restored['tasks']])
        self.assertEqual(2, restored['counts']['queued'])
        self.assertEqual({'version': 1, '_systemRecovery': True}, restored['snapshot'])


if __name__ == '__main__':
    unittest.main()
