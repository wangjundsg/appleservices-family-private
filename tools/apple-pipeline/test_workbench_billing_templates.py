import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import hashlib

import workbench_billing as billing
import workbench_billing_templates as templates
from workbench_store import Store


class BillingTemplateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'ledger')
        self.pack = {'byState': {'OR': [dict(street='1 Example Way', city='Example City', stateCode='OR', zip='97001')]}}

    def test_stable_deduplication_and_provenance(self):
        text = templates.build_templates(self.pack)
        self.pack['byState']['OR'] *= 2
        self.assertEqual(text, templates.build_templates(self.pack))
        raw = json.dumps(self.pack).encode()
        path = self.root / 'pack.json'; path.write_bytes(raw)
        with patch.object(templates, 'SHA256', hashlib.sha256(raw).hexdigest()):
            self.assertEqual({'added': 1, 'duplicates': 0}, templates.import_pack(self.store, path))
            self.assertEqual({'added': 0, 'duplicates': 1}, templates.import_pack(self.store, path))
        with self.store.connection() as db:
            profile = json.loads(db.execute('SELECT profile FROM billing_profiles').fetchone()[0])
        self.assertTrue(profile['provenance']['generatedPhone'])
        self.assertEqual(templates.COMMIT, profile['provenance']['commit'])

    def test_bad_checksum_does_not_mutate_pool(self):
        path = self.root / 'pack.json'; path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            templates.import_pack(self.store, path)
        self.assertEqual({'total': 0, 'available': 0}, billing.summary(self.store))

    def test_invalid_row_cannot_inject_another_profile(self):
        self.pack['byState']['OR'][0]['street'] = 'bad\nrow'
        with self.assertRaisesRegex(ValueError, 'row_invalid'):
            templates.build_templates(self.pack)
        self.pack['byState']['OR'][0]['street'] = 'Example'
        self.pack['byState']['OR'][0]['stateCode'] = 'AK'
        with self.assertRaisesRegex(ValueError, 'row_invalid'):
            templates.build_templates(self.pack)


if __name__ == '__main__': unittest.main()
