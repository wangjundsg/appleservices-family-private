"""Isolated integration regressions; no live accounts or provider calls."""
from collections import Counter
import json
import unittest

import test_workbench_forwarding as fixtures
from workbench_forwarding import start, reserve, source_for_task, resource_mapping, confirm, readback_binding, automatic, details, dispatch


class ForwardingIntegrationTest(unittest.TestCase):
    setUp = fixtures.ForwardingTest.setUp
    start = fixtures.ForwardingTest.start
    def auto_batch(self, count, key='auto-request'):
        names = ['fixture-' + str(i) for i in range(count)]
        for name in names:
            self.store.account(name, name + '@example.test', '', 'US', '/device/' + name)
        start(self.store, dict(requestKey=key, accounts=names, provider='auto'), self.source)

    def source(self, config, path, body=None):
        if path.endswith('forwarding-mailboxes'):
            return {'items': [{'address': 'safe' + str(i) + '@outlook.test', 'reader': 'graph',
                              'status': 'ok', 'authorization_status': 'ready', 'protection_mailboxes': []}
                             for i in range(getattr(self, 'outlook_count', 20))]}
        return fixtures.ForwardingTest.source(self, config, path, body)

    def allocations(self, count):
        result = []
        for _ in range(count):
            task = self.store.claim()
            binding = reserve(self.store, task['id'], [], self.source)
            result.append((binding['provider'], binding['selector']))
            self.assertEqual(source_for_task(self.store, task['id'])['provider'], binding['provider'])
            self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        return Counter(result)

    def test_auto_equal_sources(self):
        self.auto_batch(9)
        self.assertEqual(self.allocations(9), {('outlook', ''): 3, ('domain', 'first.test'): 3,
                                              ('domain', 'second.test'): 3})

    def test_outlook_shortage_split_between_domains(self):
        self.outlook_count = 1
        self.auto_batch(9)
        self.assertEqual(self.allocations(9), {('outlook', ''): 1, ('domain', 'first.test'): 4,
                                              ('domain', 'second.test'): 4})

    def test_missing_outlook_configuration_uses_domains(self):
        config = self.store.root / 'assets/config/forwarding-clients.json'
        data = json.loads(config.read_text())
        del data['outlook']
        config.write_text(json.dumps(data))
        self.auto_batch(5)
        counts = self.allocations(5)
        self.assertEqual(counts[('outlook', '')], 0)
        self.assertEqual(sorted(counts.values()), [2, 3])

    def test_auto_reuses_confirmed_binding(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        start(self.store, dict(requestKey='auto-reuse', accounts=['a'], provider='auto'), self.source)
        task = self.store.claim()
        self.assertEqual(binding, reserve(self.store, task['id'], [], self.source))

    def test_wait_continue_keeps_binding_and_attempt_identity(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        self.store.finish(task['id'], task['attempt_id'], 'waiting', 'forward-preflight', 'forward_hme_unavailable')
        self.store.continue_waiting(task['id'])
        next_task = self.store.claim()
        self.assertEqual(task['id'], next_task['id'])
        self.assertNotEqual(task['attempt_id'], next_task['attempt_id'])
        self.assertEqual(binding, reserve(self.store, task['id'], [], self.source))
        with self.assertRaisesRegex(ValueError, 'attempt_not_running'):
            self.store.finish(task['id'], task['attempt_id'], 'failed')

    def test_wait_does_not_override_unknown_write(self):
        task = self.start()
        reserve(self.store, task['id'], [], self.source)
        self.store.begin_operation(task['id'], 'forward-switch')
        self.store.finish(task['id'], task['attempt_id'], 'waiting', 'forward-preflight', 'forward_hme_unavailable')
        self.assertEqual(self.store.batches()[0]['tasks'][0]['state'], 'needs_review')
        with self.assertRaisesRegex(ValueError, 'task_not_continuable'):
            self.store.continue_waiting(task['id'])
        self.store.retry(task['id'])
        self.assertEqual(self.store.claim()['id'], task['id'])

    def test_retry_keeps_bound_address_when_inventory_is_down(self):
        task = self.start('outlook', '')
        binding = reserve(self.store, task['id'], [], self.source)
        def offline(*args):
            raise ValueError('forward_source_unavailable')
        self.assertEqual(binding, reserve(self.store, task['id'], [], offline))

    def test_ambiguous_previous_write_still_requires_readback(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        self.store.begin_operation(task['id'], 'forward-switch')
        self.store.finish(task['id'], task['attempt_id'], 'failed')
        next_task = self.start(key='new-forward')
        with self.assertRaisesRegex(ValueError, 'forward_previous_write_requires_readback'):
            reserve(self.store, next_task['id'], [], self.source)
        self.assertEqual(binding, reserve(self.store, next_task['id'], [], self.source, observed=binding['address']))

    def test_mapping_does_not_enable_handoff_and_replay_is_stable(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        calls = []
        def mapping(config, path, body):
            calls.append(path)
            return {'success': True, 'data': {**body, 'account_id': 'remote-a', 'admission': 'closed'}}
        self.assertEqual(resource_mapping(self.store, task['id'], mapping), 'remote-a')
        self.assertEqual(resource_mapping(self.store, task['id'], mapping), 'remote-a')
        self.assertEqual(calls, ['/api/v1/apple-resource-mappings'])
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mail_handoffs').fetchone()[0], 0)
        with self.assertRaisesRegex(ValueError, 'readback_binding_mismatch'):
            readback_binding(self.store, task['id'], 'a')
        confirm(self.store, task['id'], binding['address'], '')
        proof = readback_binding(self.store, task['id'], 'a')
        self.assertEqual(proof['account_id'], 'remote-a')
        self.assertEqual(proof['operation'], task['id'])
        self.assertNotIn('observed', proof)
        with self.assertRaisesRegex(ValueError, 'readback_binding_mismatch'):
            readback_binding(self.store, task['id'], 'b')

    def test_mapping_rejects_identity_response_drift(self):
        task = self.start()
        reserve(self.store, task['id'], [], self.source)
        def wrong(config, path, body):
            return {'success': True, 'data': {**body, 'workspace_id': 'b', 'account_id': 'remote-a', 'admission': 'closed'}}
        with self.assertRaisesRegex(ValueError, 'mapping_unconfirmed'):
            resource_mapping(self.store, task['id'], wrong)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forwarding_resource_mappings').fetchone()[0], 0)

    def test_activation_schedules_once_without_enabling_mail(self):
        self.store.create_batch('activation-fixture', 'activate', 1, {'forwardAfterActivation': True}, ['a'])
        task = self.store.claim()
        self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        self.assertEqual(details(self.store, 'a')['automatic']['state'], 'waiting')
        def offline(*args):
            raise ValueError('forward_source_unavailable')
        self.assertEqual(automatic(self.store, offline), {'scheduled': 0})
        self.assertEqual(details(self.store, 'a')['automatic']['reason'], 'forward_source_unavailable')
        self.assertEqual(automatic(self.store, self.source), {'scheduled': 1})
        self.assertEqual(automatic(self.store, self.source), {'scheduled': 0})
        next_task = self.store.claim()
        self.assertEqual(next_task['kind'], 'forward')
        self.assertEqual(next_task['account_id'], 'a')
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM mail_handoffs').fetchone()[0], 0)

    def test_defer_and_legacy_success_do_not_auto_configure(self):
        for index, snapshot in enumerate(({}, {'forwardAfterActivation': False})):
            self.store.create_batch('defer-fixture-' + str(index), 'activate', 1, snapshot, ['a'])
            task = self.store.claim()
            self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        self.assertIsNone(details(self.store, 'a')['automatic'])

    def test_late_readback_cannot_confirm_new_operation(self):
        task = self.start()
        binding = reserve(self.store, task['id'], [], self.source)
        resource_mapping(self.store, task['id'], lambda c,p,b: {'success': True, 'data': {**b, 'account_id': 'remote-a', 'admission': 'closed'}})
        confirm(self.store, task['id'], binding['address'], '')
        self.store.finish(task['id'], task['attempt_id'], 'succeeded')
        next_task = self.start(key='next-operation')
        reserve(self.store, next_task['id'], [], self.source)
        confirm(self.store, next_task['id'], binding['address'], '')
        with self.assertRaisesRegex(ValueError, 'readback_operation_mismatch'):
            readback_binding(self.store, task['id'], 'a')
        with self.assertRaisesRegex(ValueError, 'confirmation_stale'):
            confirm(self.store, task['id'], binding['address'], '')

    def test_late_attempt_cannot_mutate_current_task(self):
        task = self.start()
        self.store.finish(task['id'], task['attempt_id'], 'waiting', reason='forward_hme_unavailable')
        self.store.continue_waiting(task['id'])
        current = self.store.claim()
        request = {'operation': 'forward_observed', 'id': task['id'], 'attempt': task['attempt_id'], 'step': 'forward-switch'}
        with self.assertRaisesRegex(ValueError, 'attempt_not_running'):
            dispatch(self.store, request)
        request['attempt'] = current['attempt_id']
        self.assertEqual(dispatch(self.store, request), {'ok': True})
