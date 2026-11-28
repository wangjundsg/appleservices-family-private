import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from workbench_store import Store
from workbench_proxy import save_subscription, catalog, freeze_proxy, task_proxy, mihomo_config, archive_subscription
from workbench_cli import dispatch


class ProxyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'workbench')
        self.node = {'name':'synthetic', 'type':'trojan', 'server':'127.0.0.1', 'port':9,
                     'password':'synthetic-secret', 'sni':'example.test', 'skip-cert-verify':False}
        result = save_subscription(self.store, 'fixture', 'https://example.test/sub?token=synthetic', [self.node])
        self.subscription = result['subscriptions'][0]['id']
        self.node_id = result['nodes'][0]['id']
        self.profile = {'registration':{'local_browser_proxy':'http://127.0.0.1:7890'}, 'proxy':{'nodeId':self.node_id}}

    def task(self):
        self.store.create_batch('proxy-test-request', 'proxy_check', 1, freeze_proxy(self.store, self.profile))
        return self.store.claim()

    def test_subscription_refresh_preserves_frozen_protocol_and_hides_secrets(self):
        task = self.task()
        save_subscription(self.store, 'fixture', 'https://example.test/new', [{**self.node, 'password':'new-synthetic'}], self.subscription)
        self.assertEqual('synthetic-secret', task['snapshot']['proxyNode']['configuration']['password'])
        self.assertNotEqual(self.node_id, catalog(self.store)['nodes'][0]['id'])
        public = json.dumps(catalog(self.store))
        self.assertNotIn('synthetic-secret', public)
        self.assertNotIn('new-synthetic', public)
        self.assertNotIn('token=', public)
        archive_subscription(self.store, self.subscription)
        self.assertEqual([], catalog(self.store)['nodes'])
        self.assertEqual('trojan', task['snapshot']['proxyNode']['configuration']['type'])

    def test_owned_process_port_and_cleanup_without_global_controller(self):
        task = self.task()
        child = MagicMock(pid=123)
        child.poll.return_value = None
        popen = MagicMock(return_value=child)
        with patch('workbench_proxy.core_path', return_value='synthetic-mihomo'), patch('workbench_proxy.socket.create_connection', return_value=MagicMock()):
            with task_proxy(self.store, task, observe=lambda proxy:'192.0.2.20', popen=popen) as (proxy, snapshot, auth):
                self.assertTrue(proxy.startswith('http://127.0.0.1:'))
                self.assertEqual('192.0.2.20', snapshot['observedExit'])
                self.assertEqual('workbench', auth['username'])
                lease = catalog(self.store)['leases'][0]
                self.assertEqual(task['id'], lease['task_id'])
                command = popen.call_args.args[0]
                config = json.loads(Path(command[-1]).read_text())
                self.assertEqual('trojan', config['proxies'][0]['type'])
                self.assertFalse(config['tun']['enable'])
                self.assertEqual('', config['external-controller'])
                self.assertEqual(['MATCH,workbench-node'], config['rules'])
                directory = Path(command[2])
            self.assertFalse(directory.exists())
            self.assertEqual([], catalog(self.store)['leases'])
            child.terminate.assert_called_once()
            child.wait.assert_called_once()

    def test_default_local_route_is_observed_without_launching_core(self):
        profile = {'registration':{'local_browser_proxy':'http://127.0.0.1:7890'}}
        self.store.create_batch('local-route-test', 'proxy_check', 1, profile)
        task = self.store.claim()
        popen = MagicMock()
        with task_proxy(self.store, task, observe=lambda proxy:'192.0.2.25', popen=popen) as (proxy, snapshot, auth):
            self.assertEqual(profile['registration']['local_browser_proxy'], proxy)
            self.assertIsNone(auth)
        popen.assert_not_called()

    def test_dependencies_reject_update_without_changing_existing_nodes(self):
        with self.assertRaisesRegex(ValueError, 'proxy_node_requires_external_dependency'):
            save_subscription(self.store, 'fixture', 'https://example.test/new', [{**self.node, 'dialer-proxy':'other-node'}], self.subscription)
        self.assertEqual(self.node_id, catalog(self.store)['nodes'][0]['id'])

    def test_failed_observation_releases_port_and_records_failure(self):
        task = self.task()
        child = MagicMock(pid=123)
        child.poll.return_value = None
        with patch('workbench_proxy.core_path', return_value='synthetic-mihomo'), patch('workbench_proxy.socket.create_connection', return_value=MagicMock()):
            with self.assertRaisesRegex(ValueError, 'proxy_exit_check_failed'):
                with task_proxy(self.store, task, observe=MagicMock(side_effect=OSError('sensitive endpoint')), popen=MagicMock(return_value=child)):
                    self.fail('must not execute task')
        self.assertEqual([], catalog(self.store)['leases'])
        self.assertFalse(catalog(self.store)['nodes'][0]['check']['ok'])

    def test_one_off_check_does_not_change_profile_and_replay_uses_original_node(self):
        self.store.save_profile(self.profile)
        request = {'operation':'create_batch', 'kind':'proxy_check', 'count':1,
                   'requestKey':'one-off-check', 'proxyNodeId':''}
        original = dispatch(self.store, request)
        self.assertEqual(self.node_id, self.store.profile()['proxy']['nodeId'])
        self.assertNotIn('proxyNode', self.store.batches()[0]['snapshot'])
        archive_subscription(self.store, self.subscription)
        self.assertEqual(original, dispatch(self.store, request))
        with self.assertRaisesRegex(ValueError, 'idempotency_conflict'):
            dispatch(self.store, {**request, 'proxyNodeId':self.node_id})


if __name__ == '__main__':
    unittest.main()
