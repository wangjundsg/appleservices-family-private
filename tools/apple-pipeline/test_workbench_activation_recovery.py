import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pipeline
from workbench_store import Store
from workbench_runner import run_activation
from workbench_supply import ResourceError


class RecoveryRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=Store(self.root/'data')
        self.store.account('fixture-account','owner@example.test','Synthetic123!','US',str(self.root/'device'))
        self.store.create_batch('original-request','create',1,{})
        source=self.store.claim()
        self.executor='reg-20261129-1234567890abcdef'
        self.store.bind_task(source['id'],self.executor,'fixture-account')
        self.store.finish(source['id'],source['attempt_id'],'needs_review','terms','panel_activation_nac_failed')
        self.store.create_batch('activation-request','activate',1,{},['fixture-account'])
        self.task=self.store.claim()
        self.folder=self.root/'panel'/self.executor
        self.folder.mkdir(parents=True)
        self.manifest={'workbench_task':source['id'],'job_id':self.executor}
        self.receipt={'account_created':True,'active':False}
        pipeline.atomic(self.folder/'input.json',self.manifest)
        pipeline.atomic(self.folder/'result.json',self.receipt)
        self.bridge={'url':'http://127.0.0.1:1234/api/register/'+self.executor+'/handoff','token':'fixture'}

    def test_existing_resources_use_fresh_recovery_and_link_original_task(self):
        with patch('pipeline.Job') as job:
            job.return_value.panel_call.return_value={'activated':True,'online':True,'installation_visible':True}
            def execute(action,executor,**options):
                self.assertEqual(action,'recover-activation')
                self.assertEqual(executor,self.executor)
                self.assertEqual(options,{'allow_purchase':False,'panel_bridge':self.bridge})
                return {'status':'ready','stage':'keepalive'}
            run_activation(self.store,self.task,self.executor,self.root/'panel',self.bridge,execute)
        rows=[t for b in self.store.batches() for t in b['tasks']]
        self.assertEqual([t['state'] for t in rows],['succeeded','succeeded'])
        self.assertEqual(self.store.orders(self.task['id']),[])

    def test_active_original_receipt_cannot_start_or_buy(self):
        pipeline.atomic(self.folder/'result.json',{**self.receipt,'active':True})
        with patch('pipeline.execute') as execute:
            with self.assertRaisesRegex(ResourceError,'activation_binding_invalid'):
                run_activation(self.store,self.task,self.executor,self.root/'panel',self.bridge)
        execute.assert_not_called()

    def test_wrong_source_cannot_reuse_resources(self):
        pipeline.atomic(self.folder/'input.json',{**self.manifest,'workbench_task':'other-task'})
        with patch('pipeline.execute') as execute:
            with self.assertRaisesRegex(ResourceError,'activation_binding_invalid'):
                run_activation(self.store,self.task,self.executor,self.root/'panel',self.bridge)
        execute.assert_not_called()

    def test_expiry_has_visible_reason_and_no_device_success(self):
        run_activation(self.store,self.task,self.executor,self.root/'panel',self.bridge,
                       lambda *a,**k:{'status':'needs_review','stage':'terms','reason':'activation_expired'})
        row=next(t for b in self.store.batches() for t in b['tasks'] if t['id']==self.task['id'])
        self.assertEqual((row['state'],row['reason']),('needs_review','activation_expired'))

    def test_unknown_recovery_start_cannot_be_replayed(self):
        self.store.begin_operation(self.task['id'],'fresh-authentication')
        with patch('pipeline.execute') as execute:
            with self.assertRaisesRegex(ValueError,'operation_requires_readback'):
                run_activation(self.store,self.task,self.executor,self.root/'panel',self.bridge)
        execute.assert_not_called()
