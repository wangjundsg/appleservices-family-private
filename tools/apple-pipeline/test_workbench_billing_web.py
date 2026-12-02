import json
from pathlib import Path
import tempfile
import unittest

from workbench_store import Store
import workbench_billing as billing
from workbench_billing_web import ensure, validate_profile

PROFILE = dict(street1='1 Example Way', city='Example City', state='OR', postalCode='97001', phoneArea='503', phoneNumber='5550100')


class BillingWebTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.store=Store(Path(tmp.name)/'ledger');self.store.save_profile({})
        for n in range(12):self.store.account(f'a{n:02}',f'a{n}@example.test','fixture','US',str(Path(tmp.name)/str(n)),{},n+1)
        self.store.create_batch('web-fixture-one','family',6,{},[f'a{n:02}' for n in range(6)])
        self.store.create_batch('web-fixture-two','family',6,{},[f'a{n:02}' for n in range(6,12)])
        with self.store.connection() as db:
            self.tasks=[r[0] for r in db.execute("SELECT task_id FROM family_members WHERE role='organizer' ORDER BY account_id")]

    def test_generate_once_per_account_accept_duplicate_contacts(self):
        calls=[]
        def source(state):
            calls.append(state)
            return {'profile':PROFILE,'storageState':{'cookies':[],'origins':[]}}
        one=ensure(self.store,self.tasks[0],source)
        self.assertEqual(one,ensure(Store(self.store.root),self.tasks[0],source))
        two=ensure(self.store,self.tasks[1],source)
        self.assertEqual(2,len(calls));self.assertIsNotNone(calls[1])
        self.assertEqual(one['street1'],two['street1']);self.assertEqual(one['phoneNumber'],two['phoneNumber'])
        self.assertNotEqual(one['accountId'],two['accountId'])
        self.assertEqual(one,billing.bind(self.store,self.tasks[0]))

    def test_existing_manual_binding_is_retained(self):
        billing.import_profiles(self.store,'1 Example Way|Example City|OR|97001|5035550100')
        before=billing.bind(self.store,self.tasks[0])
        after=ensure(self.store,self.tasks[0],lambda _:self.fail('must not generate'))
        self.assertEqual(before['street1'],after['street1'])

    def test_source_failure_preserves_limits_and_can_continue_without_purchase_intent(self):
        def source(_):return {'error':'billing_source_limited','storageState':{'cookies':[],'origins':[]}}
        with self.assertRaisesRegex(ValueError,'billing_source_limited'):ensure(self.store,self.tasks[0],source)
        with self.store.connection() as db:
            self.assertEqual(0,db.execute('SELECT count(*) FROM billing_generated').fetchone()[0])
            self.assertEqual(0,db.execute('SELECT count(*) FROM operations').fetchone()[0])
            self.assertIsNotNone(db.execute("SELECT value FROM maintenance WHERE name='billing_web_storage'").fetchone())
            self.assertIsNone(db.execute("SELECT value FROM maintenance WHERE name='billing_web_lease'").fetchone())
        t=self.store.claim();self.store.finish(t['id'],t['attempt_id'],'waiting','subscription','billing_source_limited')
        self.store.continue_waiting(t['id'])

    def test_invalid_and_inflight_source(self):
        with self.assertRaisesRegex(ValueError,'invalid'):validate_profile(dict(PROFILE,phoneNumber='bad'))
        def source(_):
            with self.assertRaisesRegex(ValueError,'busy'):ensure(self.store,self.tasks[1],lambda _:self.fail('concurrent fetch'))
            return {'profile':PROFILE}
        ensure(self.store,self.tasks[0],source)


if __name__=='__main__':unittest.main()
