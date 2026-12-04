import concurrent.futures
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import pipeline
from workbench_cli import dispatch, public_profile
from workbench_forge import begin_create, created, opened, owns, released, settings
from workbench_proxy import task_proxy
from workbench_store import Store


class ForgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'ledger')
        self.profile = {'registration': {'browser_mode': 'forge', 'account_country': 'US',
            'captcha_solver': 'yes', 'egress_mode': 'roxy', 'page_locale': 'en-US',
            'local_browser_proxy': 'http://127.0.0.1:12345'}, 'concurrency': 2,
            'forge': settings({'workspaceId': 'fixture-workspace', 'projectId': 'fixture-project',
                'token': 'fixture-token', 'locale': 'en-GB', 'timeZone': 'Europe/London'}),
            'phoneCountries': [{'provider': 'hero', 'id': '1', 'iso': 'GB', 'service': 'wx'}],
            'mailWarehouses': [2], 'backup': {'retention': 2, 'intervalMinutes': 60},
            'resources': {'heroKey': 'fixture', 'otpGmailKey': 'fixture', 'captchaKey': 'fixture'}}
        self.store.save_profile(self.profile)
        self.store.create_batch('forge-batch-fixture', 'create', 2, self.profile)
        self.tasks = [self.store.claim(), self.store.claim()]

    def job(self, index):
        task = self.tasks[index]
        cfg = {'job_id': 'fixture-' + str(index), 'email': 'fixture%d@example.test' % index,
               'password': 'fixture-only', 'workbench_store': str(self.store.root),
               'workbench_task': task['id'], 'workbench_attempt': task['attempt_id'],
               'browser_mode': 'forge', 'roxy': copy.deepcopy(self.profile['forge']),
               'egress_mode': 'direct', 'captcha_solver': 'manual',
               'email_code_file': str(self.root / 'unused-code'),
               'sms': {'activation': str(index), 'key': 'fixture', 'phone': '7700900123', 'phonecc': 'GB',
                       'expires_at': pipeline.iso(pipeline.time.time() + 600)}}
        return pipeline.Job(self.root / cfg['job_id'], cfg)

    def test_configuration_freezes_engine_and_keeps_forge_parameters(self):
        request = {'operation': 'create_batch', 'kind': 'create', 'count': 1,
                   'requestKey': 'forge-selection-fixture', 'browserMode': 'forge'}
        result = dispatch(self.store, request)
        public = public_profile(self.store.profile())
        self.assertNotIn('fixture-token', json.dumps(public))
        self.assertTrue(public['forge']['tokenConfigured'])
        public['forge']['token'] = ''
        dispatch(self.store, {'operation': 'save_profile', 'profile': public})
        self.assertEqual('fixture-token', self.store.profile()['forge']['token'])
        self.assertEqual('en-GB', self.store.profile()['forge']['locale'])
        self.assertEqual(result, dispatch(self.store, request))
        with self.assertRaisesRegex(ValueError, 'idempotency_conflict'):
            dispatch(self.store, {**request, 'browserMode': 'local'})

    def test_existing_chrome_default_gets_forge_settings_without_switching(self):
        prior = copy.deepcopy(self.profile)
        prior.pop('forge')
        prior['registration'].update(browser_mode='local', egress_mode='local')
        self.store.save_profile(prior)
        dispatch(self.store, {'operation': 'initialize', 'profile': self.profile})
        self.assertEqual('local', self.store.profile()['registration']['browser_mode'])
        self.assertEqual('Europe/London', self.store.profile()['forge']['timeZone'])
        self.assertEqual('forge', self.tasks[0]['snapshot']['registration']['browser_mode'])

    def test_forge_verification_timeout_uses_shared_classification(self):
        for channel in ('email', 'phone'):
            job = self.job(0)
            job.cfg.pop('workbench_task')
            job.cfg['handoff'] = 'dashboard'
            outcome = {'state': 'waiting_input', 'evidence': channel + '_step-code-timeout', 'phone_code_submitted': False}
            def execute(args, timeout):
                return (0, {}) if args[-1].endswith('pipeline-browser.cjs') else (4, outcome)
            with patch.object(job, 'number'), patch.object(job, 'forge', return_value={'dirId': 'fixture', 'debuggingPort': 12345}), patch.object(job, 'process', side_effect=execute), patch.object(job, 'cleanup_browser'):
                with self.assertRaisesRegex(pipeline.PipelineError, 'registration_' + channel + '_code_timeout') as caught:
                    job.create()
            self.assertEqual('failed', caught.exception.state)
            self.assertTrue(job.status['verification_unfinished'])

    def test_unresolved_forge_resource_blocks_restore(self):
        from workbench_maintenance import require_workers_stopped
        job = self.job(0)
        begin_create(job)
        with self.assertRaisesRegex(ValueError, 'forge_cleanup_required'):
            require_workers_stopped(self.store)
        created(job, 'owned')
        with self.assertRaisesRegex(ValueError, 'forge_cleanup_required'):
            require_workers_stopped(self.store)
        released(job, 'owned')
        require_workers_stopped(self.store)

    def test_unknown_create_and_cross_task_directory_cannot_replay_or_cleanup(self):
        first, second = self.job(0), self.job(1)
        begin_create(first)
        with self.assertRaisesRegex(pipeline.PipelineError, 'create_requires_readback'):
            begin_create(first)
        created(first, 'owned-directory')
        begin_create(second)
        with self.assertRaisesRegex(pipeline.PipelineError, 'ownership_conflict'):
            created(second, 'owned-directory')
        pipeline.atomic(second.folder / 'browser.json', {'dirId': 'owned-directory'})
        with patch.object(second, 'forge') as api:
            second.cleanup_browser()
        api.assert_not_called()
        self.assertTrue(owns(first, 'owned-directory'))

    def test_cdp_collision_is_quarantined_without_closing_other_task(self):
        first, second = self.job(0), self.job(1)
        for job, identity in ((first, 'first'), (second, 'second')):
            begin_create(job)
            created(job, identity)
        opened(first, 'first', 12345)
        with self.assertRaisesRegex(pipeline.PipelineError, 'port_ownership_conflict'):
            opened(second, 'second', 12345)
        self.assertFalse(owns(second, 'second'))
        self.assertTrue(owns(first, 'first'))
        released(first, 'first')
        self.assertFalse(owns(first, 'first'))

    def test_two_concurrent_creators_use_separate_sessions_and_same_flow_inputs(self):
        barrier = threading.Barrier(2)
        jobs = [self.job(0), self.job(1)]
        calls = [[], []]
        def run(index):
            job = jobs[index]
            def forge(action, **body):
                calls[index].append((action, body))
                if action == 'create':
                    barrier.wait(timeout=10)
                    return {'dirId': 'browser-' + str(index)}
                if action == 'open':
                    return {'debuggingPort': 20000 + index}
                return {'deleted': ['browser-' + str(index)]}
            with patch.object(job, 'number'), patch.object(job, 'forge', side_effect=forge), patch.object(job, 'process', return_value=(0, {'state': 'success'})):
                job.create()
            return pipeline.read(job.folder / 'create-input.json')
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            inputs = list(pool.map(run, range(2)))
        for index, inp in enumerate(inputs):
            self.assertEqual(str(20000 + index), inp['cdp-port'])
            self.assertNotIn('native-browser', inp)
            self.assertEqual('en-GB', inp['expected-locale'])
            self.assertEqual('Europe/London', inp['expected-timezone'])
            self.assertEqual(str(jobs[index].folder / 'replacement-email-ready.json'), inp['replacement-email-file'])
            self.assertFalse((jobs[index].folder / 'browser.json').exists())
            self.assertTrue(jobs[index].status['account_created'])
            self.assertEqual(['create', 'open', 'close', 'delete'], [a for a, _ in calls[index]])

    def test_forge_uses_task_owned_authenticated_socks_with_original_http_upstream(self):
        children = []
        def spawn(*args, **kwargs):
            child = MagicMock(pid=123 + len(children))
            child.poll.return_value = None
            children.append(child)
            return child
        with patch('workbench_proxy.core_path', return_value='fixture-mihomo'), patch('workbench_proxy.socket.create_connection', return_value=MagicMock()):
            with task_proxy(self.store, self.tasks[0], observe=lambda p: '192.0.2.1', popen=spawn) as first:
                with task_proxy(self.store, self.tasks[1], observe=lambda p: '192.0.2.2', popen=spawn) as second:
                    self.assertNotEqual(first[0], second[0])
                    self.assertNotEqual(first[2]['password'], second[2]['password'])
                    for proxy, snapshot, auth in (first, second):
                        self.assertTrue(proxy.startswith('socks5://127.0.0.1:'))
                        cfg = json.loads((Path(snapshot['directory']) / 'config.json').read_text())
                        self.assertEqual('http', cfg['proxies'][0]['type'])
                        self.assertEqual(12345, cfg['proxies'][0]['port'])
                        self.assertFalse(cfg['tun']['enable'])
                        self.assertEqual('', cfg['external-controller'])
        for child in children:
            child.terminate.assert_called_once()


if __name__ == '__main__':
    unittest.main()
