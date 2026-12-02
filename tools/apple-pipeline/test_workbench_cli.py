import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from workbench_store import Store
from workbench_cli import dispatch


class WorkbenchEncodingTests(unittest.TestCase):
    def test_batch_freezes_resolved_provider_keys_without_purchasing(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root)
            store.save_profile({'registration':{'local_browser_proxy':'http://127.0.0.1:12345'},
                'resources':{'captchaKey':'fixture-captcha','credentialFile':'fixture-key-file'},
                'phoneCountries':[{'provider':'hero','id':'1','iso':'GB','service':'wx'}],
                'mailWarehouses':[2]})
            calls=[]
            def credentials(settings, **request):
                self.assertEqual('credentials',request['action'])
                calls.append(request['provider'])
                return {'key':'fixture-'+request['provider']}
            request={'operation':'create_batch','requestKey':'frozen-key-fixture','kind':'create','count':1}
            with patch('workbench_cli.provider_call',side_effect=credentials):
                first=dispatch(store,request)
            with patch('workbench_cli.provider_call',side_effect=AssertionError('replay must not reread credentials')):
                self.assertEqual(first,dispatch(store,request))
            self.assertEqual(['otpgmail','hero'],calls)
            resources=store.claim()['snapshot']['resources']
            self.assertEqual('fixture-otpgmail',resources['otpGmailKey'])
            self.assertEqual('fixture-hero',resources['heroKey'])
            self.assertNotIn('otpGmailKey',store.profile()['resources'])

    def test_private_json_roundtrip_ignores_windows_console_encoding(self):
        with tempfile.TemporaryDirectory() as root:
            command = [sys.executable, str(Path(__file__).with_name('workbench_cli.py')), '--root', root]
            environment = {**os.environ, 'PYTHONIOENCODING': 'gbk', 'PYTHONUTF8': '0'}
            def call(request):
                result = subprocess.run(command, input=json.dumps(request, ensure_ascii=False).encode('utf-8'),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, check=True)
                return json.loads(result.stdout.decode('utf-8'))['data']
            label = '设备 🧪 测试'
            call({'operation': 'import_accounts', 'accounts': [{'id': 'fixture', 'email': 'fixture@example.test',
                  'device_dir': root, 'metadata': {'name': label}}]})
            self.assertEqual(label, call({'operation': 'accounts'})[0]['metadata']['name'])


if __name__ == '__main__':
    unittest.main()
