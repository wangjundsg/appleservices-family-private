import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from workbench_store import Store
from workbench_forwarding import start, reserve, provision, confirm, details


class ForwardingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        for name in ('a', 'b'):
            self.store.account(name, name+'@example.test', '', 'US', '/device/'+name)
        config=Path(self.temp.name)/'assets/config/forwarding-clients.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({p:{'url':'http://127.0.0.1:8802','key':'fixture'} for p in ('domain','outlook','receipt')}))
        self.writes = 0
        self.exists = False

    def source(self, config, path, body=None):
        if path.endswith('/domains'):
            return {'items':['first.test','second.test']}
        if path.endswith('forwarding-mailboxes'):
            return {'items':[{'address':a,'reader':'graph','status':'ok','authorization_status':'ready','protection_mailboxes':deps} for a,deps in [('cyclic@outlook.test',['alias+tag@icloud.com']),('safe@outlook.test',[])]]}
        if body.get('read_only'):
            return {'address':body['address'],'exists':self.exists}
        self.writes += 1
        self.exists = True
        return {'ok':True,'address':body['address']}

    def start(self, provider='domain', selector='second.test', account='a', key='request-001'):
        request = dict(requestKey=key, accounts=[account], provider=provider, selector=selector)
        result = start(self.store, request, self.source)
        self.assertEqual(result, start(self.store, request, self.source))
        return self.store.claim()

    def test_domain_assignment_and_readback(self):
        task=self.start()
        binding=reserve(self.store,task['id'],[],self.source)
        self.assertTrue(binding['address'].endswith('@second.test'))
        self.assertEqual(binding,reserve(self.store,task['id'],[],self.source))
        provision(self.store,task['id'],self.source)
        provision(self.store,task['id'],self.source)
        self.assertEqual(self.writes,1)
        with self.assertRaisesRegex(ValueError,'readback_mismatch'):
            confirm(self.store,task['id'],'different@example.test','')
        confirm(self.store,task['id'],binding['address'],'previous@example.test')
        self.assertFalse(details(self.store,'a')['mail_flow_verified'])

    def test_unknown_write_is_not_replayed(self):
        task=self.start()
        reserve(self.store,task['id'],[],self.source)
        self.store.begin_operation(task['id'],'forward-provision')
        with self.assertRaisesRegex(ValueError,'requires_readback'):
            provision(self.store,task['id'],self.source)
        self.assertEqual(self.writes,0)

    def test_outlook_dependency_and_unique_reservation(self):
        task=self.start('outlook','')
        binding=reserve(self.store,task['id'],['alias@icloud.com'],self.source)
        self.assertEqual(binding['address'],'safe@outlook.test')
        self.store.finish(task['id'],task['attempt_id'],'failed')
        other=self.start('outlook','','b','request-002')
        with self.assertRaisesRegex(ValueError,'inventory_exhausted'):
            reserve(self.store,other['id'],['alias@icloud.com'],self.source)

    def test_account_busy_and_request_conflict(self):
        self.start()
        with self.assertRaisesRegex(ValueError,'account_busy'):
            start(self.store,dict(requestKey='new-request',accounts=['a'],provider='domain',selector='first.test'),self.source)
        with self.assertRaisesRegex(ValueError,'idempotency_conflict'):
            start(self.store,dict(requestKey='request-001',accounts=['a'],provider='domain',selector='first.test'),self.source)

    def test_interrupted_retry_keeps_task_and_unknown_receipt(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        self.store.begin_operation(task['id'], 'forward-provision')
        self.store.recover_interrupted()
        self.assertTrue(self.store.batches()[0]['tasks'][0]['readbackRetry'])
        with self.assertRaisesRegex(ValueError, 'account_busy'):
            start(self.store, dict(requestKey='another', accounts=['a'], provider='domain', selector='first.test'), self.source)
        self.store.retry(task['id'])
        retried = self.store.claim()
        self.assertEqual(task['id'], retried['id'])
        self.assertEqual(binding, reserve(self.store, task['id'], [], self.source))
        with self.assertRaisesRegex(ValueError, 'requires_readback'):
            provision(self.store, task['id'], self.source)
        self.assertEqual(self.writes, 0)
        self.exists = True
        provision(self.store, task['id'], self.source)
        self.assertEqual(self.writes, 0)

    def test_old_schema_migration_preserves_children(self):
        from workbench_store import SCHEMA
        root=Path(self.temp.name)/'old';root.mkdir()
        db=sqlite3.connect(root/'workbench.sqlite3')
        db.executescript(SCHEMA.replace(",'forward'",''))
        db.execute("INSERT INTO batches VALUES('old','old-request','hash','verify','{}',1,0)")
        db.execute("INSERT INTO tasks(id,batch_id,ordinal,state,created_at,updated_at) VALUES('old-task','old',0,'failed',1,1)")
        db.commit();db.close()
        migrated=Store(root)
        with migrated.connection() as db:
            self.assertIsNone(db.execute('PRAGMA foreign_key_check').fetchone())
            self.assertEqual(db.execute('SELECT batch_id FROM tasks').fetchone()[0],'old')


if __name__ == '__main__':
    unittest.main()
