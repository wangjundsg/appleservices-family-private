import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from workbench_cli import dispatch

from workbench_store import Store
from workbench_runner import run_create, classify


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / 'data')
        self.profile = {'registration': {'local_browser_proxy': 'http://127.0.0.1:12345', 'page_locale': 'en-US'},
                        'resources': {}, 'mailWarehouses': [2],
                        'phoneCountries': [{'provider': 'otpgmail', 'service': 'apple', 'id': 'AR', 'iso': 'AR'}]}
        self.store.create_batch('runner-request', 'create', 1, self.profile)
        self.task = self.store.claim()
        self.seed = {'executor': 'reg-20261129-1234567890abcdef', 'password': 'Synthetic1!password',
                     'first': 'Fixture', 'last': 'Account', 'birthday': '1990-01-02', 'captchaKey': 'fixture-captcha'}
        self.bridge = {'url': 'http://127.0.0.1:1234/api/register/' + self.seed['executor'] + '/handoff', 'token': 'fixture-token'}
        self.paid = []

    def test_profile_uses_original_captcha_secret_resolver_without_manual_fallback(self):
        secret = self.root / 'synthetic-secrets.json'
        secret.write_text(json.dumps({'yescaptcha_key':'synthetic-legacy-key'}))
        profile = {**self.profile, 'registration':{**self.profile['registration'], 'browser_mode':'local', 'account_country':'US', 'captcha_solver':'yes', 'egress_mode':'local'},
                   'backup':{'retention':2,'intervalMinutes':60}}
        with patch.dict('os.environ', {'YESCAPTCHA_KEY':''}), patch('pipeline._secret_candidates', return_value=[secret]):
            public = dispatch(self.store, {'operation':'initialize','profile':profile})
        self.assertTrue(public['resources']['captchaConfigured'])
        self.assertNotIn('synthetic-legacy-key', json.dumps(public))
        self.assertEqual('synthetic-legacy-key', self.store.profile()['resources']['captchaKey'])
        public['resources']['captchaKey'] = ''
        dispatch(self.store, {'operation':'save_profile','profile':public})
        self.assertEqual('synthetic-legacy-key', self.store.profile()['resources']['captchaKey'])

    def provider(self, _settings, **request):
        action = request['action']
        if action == 'mailboxOffers': return {'offers': [{'warehouse': 2, 'priceVnd': 900, 'stock': 1}]}
        if action == 'buyMailbox':
            self.paid.append(action)
            return [{'orderId': 'mail-order', 'email': 'fixture@gmail.com', 'domain': 'gmail.com', 'service': 'wx',
                     'warehouse': 2, 'price': 900, 'status': 'waiting_code', 'otp': []}]
        if action == 'phoneOffers':
            return [{'provider': 'otpgmail', 'service': 'apple', 'country': 'AR', 'price': 100, 'currency': 'VND', 'key': 'tier'}]
        if action == 'buyPhone':
            self.paid.append(action)
            return {'id': 'phone-order', 'service': {'code': 'apple'}, 'country': {'iso': 'AR'}, 'phoneNational': '5550100', 'phone': '+545550100',
                    'priceVnd': 100, 'status': 'waiting', 'codes': [], 'expiresAt': time.time()+600}
        if action == 'credentials': return {'key': 'fixture-key'}
        self.fail('unexpected provider action: '+action)

    def test_creation_uses_original_pipeline_and_frozen_baseline(self):
        def execute(action, executor, input_file, **options):
            manifest = json.loads(Path(input_file).read_text(encoding='utf-8'))
            self.assertEqual('run', action)
            self.assertEqual('US', manifest['account_country'])
            self.assertEqual('AR', manifest['sms']['phonecc'])
            self.assertEqual('yes', manifest['captcha_solver'])
            self.assertEqual('http://127.0.0.1:12345', manifest['local_browser_proxy'])
            self.assertEqual({'role': 'none'}, manifest['family'])
            self.assertFalse(options['allow_purchase'])
            return {'status': 'ready', 'account_created': True, 'handoff_complete': True, 'stage': 'keepalive'}
        run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=self.provider, execute=execute, verify=lambda:{'activated':True,'online':True,'installation_visible':True})
        self.assertEqual(['buyMailbox', 'buyPhone'], self.paid)
        self.assertEqual(1, self.store.batches()[0]['counts']['succeeded'])

    def test_forge_manifest_reuses_activation_handoff_and_resource_pipeline(self):
        self.task['snapshot']['registration']['browser_mode'] = 'forge'
        self.task['snapshot']['forge'] = {'workspaceId': 'fixture', 'projectId': 'fixture', 'token': 'fixture', 'locale': 'en-GB', 'timeZone': 'Europe/London'}
        self.task.update(runtime_proxy='socks5://127.0.0.1:23456', runtime_proxy_auth={'username': 'fixture', 'password': 'fixture-proxy'})
        def execute(action, executor, input_file, **options):
            manifest = json.loads(Path(input_file).read_text(encoding='utf-8'))
            self.assertEqual('forge', manifest['browser_mode'])
            self.assertEqual('dashboard', manifest['handoff'])
            self.assertTrue(manifest['accept_terms'])
            self.assertEqual('en-GB', manifest['roxy']['locale'])
            self.assertEqual('Europe/London', manifest['roxy']['timeZone'])
            self.assertEqual('SOCKS5', manifest['roxy']['proxyInfo']['protocol'])
            self.assertEqual(23456, manifest['roxy']['proxyInfo']['port'])
            self.assertEqual('fixture-proxy', manifest['roxy']['proxyInfo']['proxyPassword'])
            self.assertEqual(self.bridge, manifest['panel_bridge'])
            self.assertFalse(options['allow_purchase'])
            return {'status': 'ready', 'account_created': True, 'handoff_complete': True}
        with patch('workbench_forge.preflight'):
            result = run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=self.provider, execute=execute, verify=lambda: {'activated': True, 'online': True, 'installation_visible': True})
        self.assertEqual('succeeded', result['state'])
        self.assertEqual(['buyMailbox', 'buyPhone'], self.paid)

    def test_online_activation_without_visible_device_is_not_reported_complete(self):
        run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=self.provider,
                   execute=lambda *args, **kwargs:{'status':'ready','account_created':True,'handoff_complete':True},
                   verify=lambda:{'activated':True,'online':True,'installation_visible':False})
        row = self.store.batches()[0]['tasks'][0]
        self.assertEqual('needs_review', row['state'])
        self.assertEqual('device_registration_unconfirmed', row['reason'])
        self.assertFalse(row['retryable'])
        self.assertEqual(['buyMailbox','buyPhone'], self.paid)

    def test_live_browser_replacement_uses_same_task_ledger_without_rebuying_mail(self):
        import pipeline
        replacements = 0
        def provider(settings, **request):
            nonlocal replacements
            if request['action'] == 'buyPhone' and 'buyPhone' in self.paid:
                replacements += 1
                self.paid.append('replacement')
                return {'id': 'replacement-order', 'service': {'code': 'apple'}, 'country': {'iso': 'AR'},
                        'phoneNational': '5550101', 'phone': '+545550101', 'priceVnd': 100,
                        'status': 'waiting', 'codes': [], 'expiresAt': time.time()+600}
            return self.provider(settings, **request)
        def execute(action, executor, input_file, **options):
            cfg = json.loads(Path(input_file).read_text(encoding='utf-8'))
            job = pipeline.Job(Path(input_file).parent, cfg, resource_replacer=options['resource_replacer'])
            with patch.object(job, 'claim_number'):
                with self.assertRaisesRegex(pipeline.PipelineError,'replacement_browser_closed'):
                    job.replace_number(1,is_live=lambda:False)
                self.assertEqual(0,replacements)
                job.replace_number(1,is_live=lambda:True)
                job.replace_number(1,is_live=lambda:True)
            self.assertEqual('replacement-order', job.cfg['sms']['activation'])
            self.assertEqual('AR', job.cfg['sms']['phonecc'])
            self.assertEqual('fixture@gmail.com', job.cfg['email'])
            self.assertEqual(self.seed['password'], job.cfg['password'])
            job.status['account_created'] = True
            with self.assertRaisesRegex(pipeline.PipelineError,'replacement_binding_invalid'):
                options['resource_replacer'](job,2)
            return {'status': 'needs_review', 'registration_started': True}
        run_create(self.store, self.task, self.seed, self.root/'panel', self.bridge, call=provider, execute=execute)
        self.assertEqual(1, replacements)
        self.assertEqual(['buyMailbox', 'buyPhone', 'replacement'], self.paid)
        self.assertEqual(3, len(self.store.orders(self.task['id'])))

    def test_safe_retry_reuses_identity_resources_and_original_executor(self):
        def failed(action, executor, input_file, **_):
            folder = Path(input_file).parent
            (folder / 'input.json').write_text(Path(input_file).read_text(encoding='utf-8'), encoding='utf-8')
            result = {'status': 'failed', 'registration_started': False, 'reason': 'registration_page_load_failed'}
            (folder / 'result.json').write_text(json.dumps(result), encoding='utf-8')
            return result
        run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=self.provider, execute=failed)
        self.store.retry(self.task['id'])
        task = self.store.claim()
        seed = {**self.seed, 'executor': 'reg-20261129-fedcba0987654321', 'password': 'Different1!'}
        def resumed(action, executor, input_file, **_):
            self.assertEqual('resume', action)
            self.assertEqual(self.seed['executor'], executor)
            self.assertIsNone(input_file)
            cfg = json.loads((self.root / 'panel' / executor / 'input.json').read_text(encoding='utf-8'))
            self.assertEqual(self.seed['password'], cfg['password'])
            self.assertIn(self.seed['executor'], cfg['panel_bridge']['url'])
            return {'status': 'ready', 'account_created': True, 'handoff_complete': True}
        run_create(self.store, task, seed, self.root / 'panel', {**self.bridge, 'url': self.bridge['url'].replace(self.seed['executor'], seed['executor'])},
                   call=self.provider, execute=resumed, verify=lambda:{'activated':True,'online':True,'installation_visible':True})
        self.assertEqual(['buyMailbox', 'buyPhone'], self.paid)

    def test_unknown_or_registered_receipt_is_never_registration_retry(self):
        self.assertEqual(('needs_review', False), classify({'status': 'failed', 'reason': 'registration_execution_failed'}))
        self.assertEqual(('needs_review', False), classify({'status': 'failed', 'registration_started': False, 'account_created': True}))
        self.assertEqual(('needs_review', False), classify({'status': 'ready', 'account_created': True}))


if __name__ == '__main__':
    unittest.main()
