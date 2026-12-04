import concurrent.futures
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import json
import time
import unittest

from workbench_store import Store
from workbench_cli import dispatch


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / 'data')

    def test_parallel_claims_are_bounded_and_slots_unique(self):
        self.store.create_batch('parallel-fixture', 'create', 10, {'concurrency': 3})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            rows = [r for r in pool.map(lambda _: self.store.claim(), range(8)) if r]
        self.assertEqual(3, len(rows))
        self.assertEqual({0, 1, 2}, {r['runner_slot'] for r in rows})
        self.store.finish(rows[0]['id'], rows[0]['attempt_id'], 'succeeded')
        next_task = self.store.claim()
        self.assertEqual(rows[0]['runner_slot'], next_task['runner_slot'])
        with self.assertRaisesRegex(ValueError, 'attempt_not_running'):
            self.store.finish(rows[0]['id'], rows[0]['attempt_id'], 'failed')
        self.assertIsNone(self.store.claim())

    def test_old_snapshot_and_other_batches_stay_serial(self):
        self.store.create_batch('legacy-fixture', 'create', 1, {})
        self.store.create_batch('parallel-fixture', 'create', 2, {'concurrency': 4})
        first = self.store.claim()
        self.assertIsNone(self.store.claim())
        self.store.finish(first['id'], first['attempt_id'], 'succeeded')
        self.assertIsNotNone(self.store.claim())
        self.assertIsNotNone(self.store.claim())

    def test_recovery_cannot_touch_live_slot(self):
        from workbench_concurrency import runner_lock, idle_runners
        self.store.create_batch('parallel-fixture', 'create', 2, {'concurrency': 2})
        first, second = self.store.claim(), self.store.claim()
        with ExitStack() as locks:
            locks.enter_context(runner_lock(self.store, first))
            locks.enter_context(runner_lock(self.store, second))
            self.assertEqual({'busy': True}, dispatch(self.store, {'operation': 'recover'}))
            self.assertEqual(2, len(self.store.running()))
            with self.assertRaises(OSError):
                with idle_runners(self.store):
                    self.fail('live runner must block offline restore')
        self.assertEqual({'busy': False}, dispatch(self.store, {'operation': 'recover'}))
        self.assertEqual([], self.store.running())
        self.assertTrue(all(t['state'] == 'needs_review' for t in self.store.batches()[0]['tasks']))

    def test_runner_rejects_slot_not_owned_by_attempt(self):
        from workbench_concurrency import runner_lock
        self.store.create_batch('slot-fixture', 'create', 1, {})
        task = self.store.claim()
        with self.assertRaisesRegex(ValueError, 'runner_slot_mismatch'):
            with runner_lock(self.store, {**task, 'runner_slot':1}):
                self.fail('wrong slot accepted')

    def test_selection_idempotency_is_checked_inside_claim_database_transaction(self):
        def create(n):
            try:
                return self.store.create_batch('same-key-fixture','create',2,
                    {'concurrency':n,'_creationSelections':{'concurrency':n}})
            except ValueError as error:
                return str(error)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create,[1,2]))
        self.assertEqual(1,results.count('idempotency_conflict'))
        self.assertEqual(1,len(self.store.batches()))

    def test_non_creation_remains_exclusive(self):
        self.store.create_batch('check-fixture', 'proxy_check', 1, {'concurrency': 4})
        self.store.create_batch('parallel-fixture', 'create', 2, {'concurrency': 4})
        task = self.store.claim()
        self.assertIsNone(self.store.claim())
        self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        self.assertIsNotNone(self.store.claim())

    def test_parallel_executors_keep_resources_manifests_and_receipts_separate(self):
        from workbench_runner import run_create
        from workbench_concurrency import runner_lock
        profile = {'concurrency':2,'registration':{'local_browser_proxy':'http://127.0.0.1:12345','page_locale':'en-US'},
                   'resources':{},'mailWarehouses':[2],
                   'phoneCountries':[{'provider':'otpgmail','service':'apple','id':'AR','iso':'AR'}]}
        self.store.create_batch('execution-fixture','create',2,profile)
        tasks = [self.store.claim(),self.store.claim()]
        barrier = threading.Barrier(2)
        manifests = []
        def run(n):
            task = tasks[n]
            seed = {'executor':'reg-20261204-'+str(n+1)*16,'password':'Fixture1!password'+str(n),
                    'first':'Fixture','last':'Account','birthday':'1990-01-02','captchaKey':'fixture'}
            def provider(settings, **request):
                action = request['action']
                if action == 'mailboxOffers': return {'offers':[{'warehouse':2,'priceVnd':500,'stock':10}]}
                if action == 'buyMailbox': return [{'orderId':'mail-'+str(n),'email':'fixture'+str(n)+'@gmail.com','domain':'gmail.com',
                    'service':'wx','warehouse':2,'price':500,'status':'waiting_code','otp':[]}]
                if action == 'phoneOffers': return [{'provider':'otpgmail','service':'apple','country':'AR','price':100,'currency':'VND','key':'tier'}]
                if action == 'buyPhone': return {'id':'phone-'+str(n),'service':{'code':'apple'},'country':{'iso':'AR'},
                    'phoneNational':'555010'+str(n),'phone':'+54555010'+str(n),'priceVnd':100,'status':'waiting','codes':[],'expiresAt':time.time()+600}
                if action == 'credentials': return {'key':'fixture'}
                self.fail('unexpected provider action')
            def execute(action, executor, filename, **options):
                manifest = json.loads(Path(filename).read_text(encoding='utf-8'))
                self.assertEqual(task['id'],manifest['workbench_task'])
                self.assertEqual(seed['password'],manifest['password'])
                self.assertEqual('fixture'+str(n)+'@gmail.com',manifest['email'])
                self.assertEqual('phone-'+str(n),manifest['sms']['activation'])
                self.assertIn(executor,manifest['panel_bridge']['url'])
                manifests.append(filename)
                barrier.wait(timeout=10)
                return {'status':'ready','account_created':True,'handoff_complete':True}
            with runner_lock(self.store,task):
                return run_create(self.store,task,seed,Path(self.temp.name)/'panel',{'url':'http://127.0.0.1:1234','token':'fixture'},
                    call=provider,execute=execute,verify=lambda:{'activated':True,'online':True,'installation_visible':True})
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, range(2)))
        self.assertTrue(all(r['state']=='succeeded' for r in results))
        self.assertEqual(2,len(set(manifests)))
        self.assertEqual(2,self.store.batches()[0]['counts']['succeeded'])


if __name__ == '__main__':
    unittest.main()
