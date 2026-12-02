import tempfile
import unittest
from pathlib import Path
from workbench_store import Store
from workbench_recovery import recover
from workbench_account_query import query
from workbench_commerce import authorize_handoff


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        for n in range(6):
            self.store.account(str(n), f'fixture{n}@example.test', 'fixture', 'US', str(Path(self.temp.name)/str(n)), {'accountState':'normal'})

    def test_disabled_filter_and_admission(self):
        with self.store.transaction() as db:
            db.execute("UPDATE accounts SET metadata=json_set(metadata,'$.accountState','disabled') WHERE id='0'")
        self.assertEqual(['0'],query(self.store,{'accountState':'disabled','ids':True})['ids'])
        self.assertEqual(5,query(self.store,{'accountState':'normal'})['total'])
        with self.assertRaisesRegex(ValueError,'account_protected'):
            self.store.create_batch('blocked-request','verify',1,{},['0'])
        with self.assertRaisesRegex(ValueError,'account_protected'):
            authorize_handoff(self.store,'blocked-import',['0'])

    def test_search_and_unactivated_filter_match_display(self):
        self.assertEqual(2,query(self.store,{'q':'fixture0@example.test\uFF0Cfixture1@example.test'})['total'])
        with self.store.transaction() as db:
            db.execute("UPDATE accounts SET metadata=json_set(metadata,'$.activationResult','needs_review') WHERE id='0'")
        self.assertIn('0',query(self.store,{'activation':'inactive','ids':True})['ids'])

    def test_recovery_never_clears_unknown_write_and_finishes(self):
        self.store.create_batch('family-request','family',6,{},[str(n) for n in range(6)])
        task=self.store.claim()
        self.store.begin_operation(task['id'],'gift-redeem')
        for n in range(3):
            self.store.finish(task['id'],task['attempt_id'],'needs_review',reason='gift_redemption_requires_readback')
            with self.store.connection() as db:
                at=db.execute('SELECT updated_at FROM tasks WHERE id=?',(task['id'],)).fetchone()[0]
            recover(self.store,at+120)
            with self.assertRaisesRegex(ValueError,'operation_requires_readback'):
                self.store.begin_operation(task['id'],'gift-redeem')
            if n<2:
                task=self.store.claim()
        with self.store.connection() as db:
            row=db.execute('SELECT state,reason FROM tasks WHERE id=?',(task['id'],)).fetchone()
        self.assertEqual(('failed','gift_redemption_requires_readback'),tuple(row))

    def test_historical_job_not_opted_in(self):
        batch=self.store.create_batch('historic-family','family',6,{},[str(n) for n in range(6)])
        task=self.store.claim()
        self.store.finish(task['id'],task['attempt_id'],'needs_review',reason='family_readback_required')
        with self.store.transaction() as db:
            db.execute("UPDATE batches SET snapshot='{}' WHERE id=?",(batch,))
        recover(self.store,10**12)
        self.assertEqual('needs_review',self.store.batches()[0]['tasks'][0]['state'])
