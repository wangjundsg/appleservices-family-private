import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WorkbenchEncodingTests(unittest.TestCase):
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
