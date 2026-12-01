import concurrent.futures
import tempfile
import time
import unittest
from pathlib import Path
from workbench_store import Store
from workbench_cli import dispatch
import workbench_family_auto as auto
import workbench_billing as billing


class AutoFamilyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=Store(Path(self.temp.name)/'ledger');self.store.save_profile({})
        for n in range(14): self.store.account(f'a{n:02}',f'fixture{n}@example.test','fixture','US',str(Path(self.temp.name)/str(n)),{},n+1)

    def planner(self,groups=1):
        result=dispatch(self.store,{'operation':'family_auto_start','requestKey':'fixture-auto','groups':groups})
        self.assertEqual(result,dispatch(self.store,{'operation':'family_auto_start','requestKey':'fixture-auto','groups':groups}))
        task=self.store.claim();self.assertIsNone(task['account_id']);return task

    def test_checks_reservations_and_bounded_groups(self):
        t=self.planner()
        for n in range(5): auto.record(self.store,t['id'],f'a{n:02}',True,'eligible')
        auto.record(self.store,t['id'],'a05',False,'family_not_eligible')
        self.assertEqual(0,auto.finalize(self.store,t['id'])['groups'])
        auto.record(self.store,t['id'],'a06',True,'eligible')
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(lambda _:auto.finalize(self.store,t['id']),range(3)))
        self.assertEqual(1,sum(r['groups'] for r in results))
        families=self.store.families();self.assertEqual(1,len(families))
        ids={m['account_id'] for m in families[0]['members']}
        self.assertEqual({'a00','a01','a02','a03','a04','a06'},ids)
        self.assertTrue(ids.isdisjoint({r['id'] for r in auto.candidates(self.store)}))
        self.assertEqual(1,auto.finalize(self.store,t['id'])['totalGroups'])
        self.store.stop(t['batch_id'])
        with self.store.connection() as db:
            self.assertEqual(0,db.execute("SELECT count(*) FROM tasks WHERE state='queued'").fetchone()[0])

    def test_stale_checks_and_stopped_plan_never_reserve(self):
        t=self.planner()
        for n in range(6): auto.record(self.store,t['id'],f'a{n:02}',True,'eligible')
        with self.store.transaction() as db: db.execute('UPDATE family_candidate_checks SET checked_at=?',(time.time()-301,))
        self.assertEqual(0,auto.finalize(self.store,t['id'])['groups'])
        self.store.stop(t['batch_id'])
        with self.assertRaisesRegex(ValueError,'stopped'): auto.finalize(self.store,t['id'])

    def test_auto_group_does_not_fill_unchecked_partial(self):
        self.store.create_batch('partial-fixture','family',1,{},['a13'])
        t=self.planner()
        for n in range(6): auto.record(self.store,t['id'],f'a{n:02}',True,'eligible')
        auto.finalize(self.store,t['id'])
        self.assertEqual([1,6],sorted(len(f['members']) for f in self.store.families()))

    def test_billing_duplicates_binding_and_no_public_contact_values(self):
        first='1 Example Way | Example City | OH | 43105 | (503) 555-0100'
        duplicate='1 example way|Example City|OH|43105|5035550101'
        self.assertEqual({'added':1,'duplicates':1},billing.import_profiles(self.store,first+'\n'+duplicate))
        self.assertEqual(0,billing.import_profiles(self.store,'2 Example Way|Example City|OH|43105|+1 5035550100')['added'])
        self.assertEqual({'total':1,'available':1},billing.summary(self.store))
        with self.assertRaises(ValueError): billing.import_profiles(self.store,first+'\ninvalid')
        self.store.create_batch('billing-family','family',6,{},[f'a{n:02}' for n in range(6)])
        task=self.store.claim()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            rows=list(pool.map(lambda _:billing.bind(self.store,task['id']),range(3)))
        self.assertEqual(1,len({r['id'] for r in rows}));self.assertEqual(0,billing.summary(self.store)['available'])
        self.store.create_batch('billing-family-two','family',6,{},[f'a{n:02}' for n in range(6,12)])
        with self.store.connection() as db: other=db.execute("SELECT task_id FROM family_members WHERE account_id='a06'").fetchone()[0]
        self.assertIsNone(billing.bind(self.store,other))

    def test_only_definite_billing_rejection_allows_purchase_retry(self):
        self.store.create_batch('rejection-family','family',6,{},[f'a{n:02}' for n in range(6)])
        t=self.store.claim();self.store.begin_operation(t['id'],'subscription-buy')
        with self.assertRaisesRegex(ValueError,'readback'): self.store.begin_operation(t['id'],'subscription-buy')
        dispatch(self.store,{'operation':'commerce_billing_rejected','id':t['id']})
        self.store.finish(t['id'],t['attempt_id'],'waiting','subscription','subscription_billing_required')
        self.store.continue_waiting(t['id'])
        self.assertFalse(self.store.begin_operation(t['id'],'subscription-buy')['existing'])

if __name__=='__main__': unittest.main()
