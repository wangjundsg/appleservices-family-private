import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workbench_store import Store
from workbench_forwarding import start, reserve, provision, confirm, details
from workbench_forwarding import check_expected, dispatch as forward_dispatch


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

    def test_explicit_replacement_excludes_previous_and_keeps_receipt(self):
        old = self.start('outlook', '')
        prior = reserve(self.store, old['id'], ['alias@icloud.com'], self.source)
        confirm(self.store, old['id'], prior['address'], '')
        self.store.finish(old['id'], old['attempt_id'], 'succeeded')
        request = dict(requestKey='failure-operation-001', accounts=['a'], provider='auto', replaceExisting=True)
        queued = start(self.store, request, self.source)
        self.assertEqual(queued, start(self.store, request, self.source))
        task = self.store.claim()
        selected = reserve(self.store, task['id'], [], self.source, observed=prior['address'])
        self.assertNotEqual(prior['address'], selected['address'])
        self.assertEqual(selected, reserve(self.store, task['id'], [], self.source))
        with self.assertRaisesRegex(ValueError, 'idempotency_conflict'):
            start(self.store, {**request, 'replaceExisting': False}, self.source)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM forwarding_bindings WHERE id=?', (prior['id'],)).fetchone()[0], 'confirmed')
        confirm(self.store, task['id'], selected['address'], prior['address'])
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM forwarding_bindings WHERE id=?', (prior['id'],)).fetchone()[0], 'previous')

    def test_expected_binding_stops_changed_version_and_resumes_same_task(self):
        request = dict(requestKey='expected-binding-fixture', accounts=['a'], provider='auto',
                       replaceExisting=True, expectedOperation='previous-operation', expectedAddress='old@example.test')
        start(self.store, request, self.source)
        task = self.store.claim()
        binding = reserve(self.store, task['id'], [], self.source, observed='old@example.test')
        current = {'operation': 'previous-operation', 'address': 'old@example.test', 'provider': 'outlook'}
        posts = []
        def call(config, path, body=None):
            if path.endswith('/receipt'):
                if body is None:
                    return {'success': True, 'data': {'configured': True, 'receipt': current}}
                posts.append(body)
                return {'success': True}
            if path.endswith('/binding'):
                return {'ok': True}
            self.fail('unexpected call')
        with patch('workbench_forwarding.resource_mapping', return_value='remote-fixture'):
            self.assertTrue(check_expected(self.store, task['id'], 'old@example.test', call)['ok'])
            current['operation'] = 'manually-replaced'
            with self.assertRaisesRegex(ValueError, 'forward_superseded'):
                check_expected(self.store, task['id'], 'old@example.test', call)
            current['operation'] = 'previous-operation'
            with self.assertRaisesRegex(ValueError, 'forward_superseded'):
                check_expected(self.store, task['id'], 'changed@example.test', call)
            with patch('workbench_forwarding.request_source', side_effect=call), patch('workbench_forwarding.check_expected', wraps=lambda store, task, observed: check_expected(store, task, observed, call)):
                forward_dispatch(self.store, {'operation': 'forward_receipt_prepare', 'id': task['id'], 'attempt': task['attempt_id'], 'previous': 'old@example.test'})
            self.assertEqual('previous-operation', posts[0]['expected_operation'])
            self.assertEqual('old@example.test', posts[0]['expected_address'])
            current.update(operation=task['id'], address=binding['address'], provider=binding['provider'], phase='preparing')
            self.assertTrue(check_expected(self.store, task['id'], 'old@example.test', call)['ok'])
            self.assertTrue(check_expected(self.store, task['id'], binding['address'], call)['ok'])
        self.assertEqual(start(self.store, request, self.source), start(self.store, request, self.source))
        with self.assertRaisesRegex(ValueError, 'idempotency_conflict'):
            start(self.store, {**request, 'expectedOperation': 'new-version'}, self.source)

    def test_expected_address_is_excluded_before_apple_readback_is_available(self):
        request = dict(requestKey='expected-exclusion-fixture', accounts=['a'], provider='auto',
                       replaceExisting=True, expectedOperation='previous-operation', expectedAddress='safe@outlook.test')
        start(self.store, request, self.source)
        task = self.store.claim()
        binding = reserve(self.store, task['id'], ['alias@icloud.com'], self.source, observed='')
        self.assertNotEqual('safe@outlook.test', binding['address'])

    def test_replacement_can_reserve_second_outlook(self):
        first = self.start('outlook', '')
        prior = reserve(self.store, first['id'], ['alias@icloud.com'], self.source)
        self.store.finish(first['id'], first['attempt_id'], 'succeeded')
        start(self.store, dict(requestKey='replace-outlook', accounts=['a'], provider='auto', replaceExisting=True), self.source)
        task = self.store.claim()
        # Occupy both domain buckets so the next choice must be a new Outlook.
        with self.store.transaction() as db:
            for i, domain in enumerate(('first.test', 'second.test')):
                db.execute('INSERT INTO forwarding_bindings VALUES(?,?,?,?,?,?,?,?,NULL)', (str(i), 'b', 'domain', domain, 'used@'+domain, 'http://127.0.0.1:8802', 'confirmed', i))
        def source(config, path, body=None):
            data = self.source(config, path, body)
            if path.endswith('forwarding-mailboxes'):
                data['items'].append(dict(address='next@outlook.test', reader='graph', status='ok', authorization_status='ready', protection_mailboxes=[]))
            return data
        selected = reserve(self.store, task['id'], ['alias@icloud.com'], source, observed=prior['address'])
        self.assertEqual(selected['address'], 'next@outlook.test')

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

    def test_binding_constraint_migration_preserves_history_and_foreign_keys(self):
        from workbench_forwarding import SCHEMA as forwarding_schema
        from workbench_store import SCHEMA
        root = self.root if hasattr(self, 'root') else Path(self.temp.name) / 'legacy-bindings'
        root.mkdir(exist_ok=True)
        db = sqlite3.connect(root / 'workbench.sqlite3')
        db.executescript(SCHEMA)
        db.executescript(forwarding_schema.replace('confirmed_at REAL);', 'confirmed_at REAL,\n UNIQUE(account_id,provider,selector));', 1))
        db.execute("INSERT INTO accounts VALUES('a','a@example.test','','US',1,'/a','{}')")
        db.execute("INSERT INTO batches VALUES('old','old-request','hash','forward','{}',1,0)")
        db.execute("INSERT INTO tasks(id,batch_id,ordinal,account_id,state,created_at,updated_at) VALUES('old-task','old',0,'a','succeeded',1,1)")
        db.execute("INSERT INTO forwarding_bindings VALUES('binding','a','outlook','','old@example.test','http://127.0.0.1:1','confirmed',1,1)")
        db.execute("INSERT INTO forwarding_tasks VALUES('old-task','binding')")
        db.execute("INSERT INTO forwarding_history VALUES(1,'a','old-task','binding','',1)")
        db.commit()
        db.close()
        migrated = Store(root)
        with migrated.connection() as db:
            self.assertIsNone(db.execute('PRAGMA foreign_key_check').fetchone())
            self.assertEqual('binding', db.execute('SELECT binding_id FROM forwarding_history').fetchone()[0])
            db.execute("INSERT INTO forwarding_bindings VALUES('next','a','outlook','','new@example.test','http://127.0.0.1:1','reserved',2,NULL)")


if __name__ == '__main__':
    unittest.main()
