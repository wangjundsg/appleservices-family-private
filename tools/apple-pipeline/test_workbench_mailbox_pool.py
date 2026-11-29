import json
from pathlib import Path
import time
import unittest

import pipeline
from test_workbench_runner import RunnerTests
from workbench_runner import run_create, classify
from workbench_mailbox_pool import acquire, retain, valid_handoff, summary, review_phone_rejection
from workbench_backup import Backups
from workbench_supply import ResourceError


class MailboxPoolTests(unittest.TestCase):
    setUp = RunnerTests.setUp
    provider = RunnerTests.provider

    def failed_sms(self, *, submitted=False):
        def execute(action, executor, input_file, **options):
            cfg = pipeline.read(input_file)
            folder = Path(input_file).parent
            pipeline.atomic(folder / 'input.json', cfg)
            result = {'stage': 'create', 'status': 'failed', 'active': False, 'account_created': False,
                      'registration_started': True, 'verification_unfinished': True,
                      'reason': 'registration_phone_code_timeout'}
            pipeline.atomic(folder / 'result.json', result)
            event = {'kind': 'final', 'state': 'waiting_input', 'evidence': 'phone_step-code-timeout', 'phone_code_submitted': submitted}
            (folder / 'run.jsonl').write_text(json.dumps(event)+'\n', encoding='utf-8')
            return result
        run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=self.provider, execute=execute)
        self.folder = self.root / 'panel' / self.seed['executor']

    def next_task(self):
        self.store.create_batch('second-task', 'create', 1, self.profile)
        return self.store.claim()

    def legacy_rejection(self):
        import hashlib
        self.failed_sms(submitted=True)
        receipt=pipeline.read(self.folder/'result.json')
        receipt.update(status='needs_review',reason='awaiting_email')
        pipeline.atomic(self.folder/'result.json',receipt)
        events=[{'kind':'step','state':'email_step'},
                {'kind':'error','error':'page_transition_timeout'},
                {'kind':'evidence','at':'fail-shot','tag':'synthetic-rejection'},
                {'kind':'final','state':'unknown','evidence':'page_transition_timeout','submitted':True}]
        (self.folder/'run.jsonl').write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
        (self.folder/'synthetic-rejection.png').write_bytes(b'operator-reviewed-synthetic-fixture')
        return hashlib.sha256(b'operator-reviewed-synthetic-fixture').hexdigest()

    def test_legacy_unknown_requires_visual_review_and_preserves_original_evidence(self):
        digest=self.legacy_rejection()
        original={name:(self.folder/name).read_bytes() for name in ('run.jsonl','result.json')}
        self.assertFalse(retain(self.store,self.task['id'],self.root/'panel'))
        self.assertTrue(review_phone_rejection(self.store,self.task['id'],self.root/'panel','synthetic-rejection.png',digest))
        self.assertEqual('available',summary(self.store)[0]['state'])
        row=self.store.batches()[0]['tasks'][0]
        self.assertEqual((row['state'],row['stage'],row['reason']),('failed','phone','mailbox_retained'))
        for name,data in original.items():self.assertEqual(data,(self.folder/name).read_bytes())
        self.assertIsNotNone(acquire(self.store,self.next_task()['id'],self.root/'panel',self.reuse_provider))

    def test_review_cannot_release_submitted_code_or_changed_screenshot(self):
        digest=self.legacy_rejection()
        with self.assertRaisesRegex(ResourceError,'requires_readback'):
            review_phone_rejection(self.store,self.task['id'],self.root/'panel','synthetic-rejection.png','0'*64)
        marker=self.folder/'phone-fixture-code-fixture.json'
        marker.write_text('{}')
        with self.assertRaisesRegex(ResourceError,'requires_readback'):
            review_phone_rejection(self.store,self.task['id'],self.root/'panel','synthetic-rejection.png',digest)
        marker.unlink()
        review_phone_rejection(self.store,self.task['id'],self.root/'panel','synthetic-rejection.png',digest)
        (self.folder/'synthetic-rejection.png').write_bytes(b'changed')
        with self.assertRaisesRegex(ResourceError,'requires_readback'):
            acquire(self.store,self.next_task()['id'],self.root/'panel',self.reuse_provider)

    def reuse_provider(self, settings, **request):
        action = request['action']
        if action == 'readMailbox':
            old = json.loads(self.store.orders(self.task['id'], 'mail')[0]['receipt'])['response']
            return {**old, 'status': 'completed', 'nextCodeBlocked': False, 'rentExpiresAt': time.time()+10000,
                    'nextCodeFee': {'feePriceVnd': 0, 'freeUntil': time.time()+5000}, 'otp': [{'code': '654321'}]}
        if action == 'nextMailboxCode':
            self.paid.append('free-next-code')
            return {'listening': True}
        if action == 'buyPhone':
            receipt = self.provider(settings, **request)
            return {**receipt, 'id': 'second-phone', 'phoneNational': '5550109', 'phone': '+545550109'}
        return self.provider(settings, **request)

    def test_next_task_reuses_mail_identity_and_buys_only_phone(self):
        self.failed_sms()
        evidence_before = (self.folder / 'result.json').read_bytes()
        self.assertEqual('available', summary(self.store)[0]['state'])
        task = self.next_task()
        seed = {**self.seed, 'executor': 'reg-20261129-abcdef1234567890', 'password': 'UnusedNew1!password'}
        def execute(action, executor, input_file, **options):
            cfg = pipeline.read(input_file)
            self.assertNotEqual(self.folder, Path(input_file).parent)
            self.assertEqual('fixture@gmail.com', cfg['email'])
            self.assertEqual(self.seed['password'], cfg['password'])
            self.assertEqual('second-phone', cfg['sms']['activation'])
            self.assertTrue(valid_handoff(self.store, cfg, self.seed['executor'], self.root / 'panel'))
            return {'status': 'ready', 'stage': 'keepalive', 'account_created': True, 'handoff_complete': True}
        run_create(self.store, task, seed, self.root / 'panel', self.bridge, call=self.reuse_provider,
                   execute=execute, verify=lambda: {'activated': True, 'online': True, 'installation_visible': True})
        self.assertEqual(['buyMailbox', 'buyPhone', 'free-next-code', 'buyPhone'], self.paid)
        self.assertEqual(evidence_before, (self.folder / 'result.json').read_bytes())
        self.assertEqual(self.store.orders(self.task['id'], 'mail')[0]['id'], self.store.orders(task['id'], 'mail')[0]['id'])
        self.assertEqual('consumed', summary(self.store)[0]['state'])
        self.assertTrue(self.store.integrity())

    def test_submitted_sms_and_mutated_evidence_never_reuse(self):
        self.failed_sms(submitted=True)
        self.assertEqual([], summary(self.store))
        self.assertFalse(retain(self.store, self.task['id'], self.root / 'panel'))
        event = {'kind': 'final', 'state': 'waiting_input', 'evidence': 'phone_step-code-timeout', 'phone_code_submitted': False}
        (self.folder / 'run.jsonl').write_text(json.dumps(event), encoding='utf-8')
        self.assertTrue(retain(self.store, self.task['id'], self.root / 'panel'))
        task = self.next_task()
        result = pipeline.read(self.folder / 'result.json')
        result['account_created'] = True
        pipeline.atomic(self.folder / 'result.json', result)
        with self.assertRaisesRegex(ResourceError, 'requires_readback'):
            acquire(self.store, task['id'], self.root / 'panel', self.reuse_provider)
        self.assertEqual(['buyMailbox', 'buyPhone'], self.paid)

    def test_free_window_expiry_does_not_charge_or_reopen(self):
        self.failed_sms()
        task = self.next_task()
        def provider(settings, **request):
            value = self.reuse_provider(settings, **request)
            self.assertEqual('readMailbox', request['action'])
            value['nextCodeFee']['feePriceVnd'] = 350
            return value
        self.assertIsNone(acquire(self.store, task['id'], self.root / 'panel', provider))
        self.assertEqual('mailbox_reuse_fee_required', summary(self.store)[0]['state'])
        self.assertEqual(['buyMailbox', 'buyPhone'], self.paid)

    def test_retrying_free_reopen_does_not_lease_to_another_task(self):
        self.failed_sms()
        task = self.next_task()
        first = acquire(self.store, task['id'], self.root / 'panel', self.reuse_provider)
        again = acquire(self.store, task['id'], self.root / 'panel', self.reuse_provider)
        self.assertEqual(first['order_id'], again['order_id'])
        self.assertIsNone(acquire(self.store, 'unclaimed-task', self.root / 'panel', self.reuse_provider))
        with self.assertRaisesRegex(ValueError, 'mailbox_retained'):
            self.store.retry(self.task['id'])

    def test_backup_preserves_reuse_links_and_two_generations(self):
        self.failed_sms()
        task = self.next_task()
        acquire(self.store, task['id'], self.root / 'panel', self.reuse_provider)
        backups = Backups(self.store, self.root / 'backups')
        selected = backups.create()
        backups.create()
        backups.restore(selected, offline=True)
        self.assertEqual(2, len(backups.list()))
        self.assertEqual(self.task['id'], summary(self.store)[0]['source_task_id'])
        self.assertEqual(task['id'], summary(self.store)[0]['leased_task_id'])
        self.assertEqual(1, len(self.store.orders(task['id'], 'mail')))
        self.assertTrue(self.store.integrity())

    def test_explicit_refusal_and_email_timeout_are_failed_without_retry(self):
        self.assertEqual(('failed', False), classify({'creation_rejected': True, 'registration_started': True}))
        self.assertEqual(('failed', False), classify({'verification_unfinished': True, 'reason': 'registration_email_code_timeout', 'registration_started': True}))
        self.assertEqual(('needs_review', False), classify({'reason': 'registration_email_code_timeout', 'registration_started': True}))

    def test_inline_rejected_mailbox_replacement_uses_ledger_and_same_phone(self):
        def provider(settings, **request):
            result = self.provider(settings, **request)
            if request['action'] == 'buyMailbox' and self.paid.count('buyMailbox') > 1:
                return [{**result[0], 'orderId': 'replacement-mail', 'email': 'replacement@gmail.com'}]
            return result
        def execute(action, executor, input_file, **options):
            cfg = pipeline.read(input_file)
            job = pipeline.Job(Path(input_file).parent, cfg, resource_replacer=options['resource_replacer'])
            job.replace_email(1, is_live=lambda: True)
            job.replace_email(1, is_live=lambda: True)
            self.assertEqual('replacement@gmail.com', job.cfg['email'])
            self.assertEqual('phone-order', job.cfg['sms']['activation'])
            self.assertEqual(2, len(self.store.orders(self.task['id'], 'mail')))
            return {'status': 'failed', 'stage': 'create', 'registration_started': False, 'reason': 'registration_execution_failed'}
        from unittest.mock import patch
        with patch('pipeline.STATE', self.root / 'panel'):
            run_create(self.store, self.task, self.seed, self.root / 'panel', self.bridge, call=provider, execute=execute)
        self.assertEqual(['buyMailbox', 'buyPhone', 'buyMailbox'], self.paid)


del RunnerTests

if __name__ == '__main__':
    unittest.main()
