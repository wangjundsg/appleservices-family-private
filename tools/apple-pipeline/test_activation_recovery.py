import unittest
from unittest.mock import patch
import test_pipeline as fixture
p=fixture.p


class ActivationRecoveryTests(unittest.TestCase):
    setUp=fixture.PipelineTests.setUp
    def test_unauthorized_reauthenticates_once_and_ignores_old_worker(self):
        self.job.cfg['handoff']='dashboard'
        sequence=iter([{}, {'worker_pid':9,'failed':True},
            {'worker_pid':10,'failed':True,'failure_reason':'automatic_activation_unauthorized'},
            {'worker_pid':10,'failed':True,'failure_reason':'automatic_activation_unauthorized'},
            {'worker_pid':11,'waiting_sms':True},
            {'worker_pid':11,'activated':True,'online':True},
            {'worker_pid':11,'activated':True,'online':True}])
        actions=[]
        def call(action,**body):
            actions.append(action)
            if action=='observe': return next(sequence)
            return {'ok':True,'worker_pid':11 if action=='restart-activation' else 10}
        with patch.object(self.job,'panel_call',side_effect=call), patch.object(self.job,'next_code',return_value='123456'), patch.object(p,'sms_call',return_value='ACCESS_RETRY_GET'), patch.object(p.time,'sleep'):
            self.job.dashboard_handoff()
        self.assertEqual(actions.count('restart-activation'),1)
        self.assertIn('sms-restart',actions)
        self.assertNotIn('activate-saved',actions)
        self.assertEqual(self.job.status['status'],'ready')

    def test_confirmed_failures_have_no_fixed_recovery_count(self):
        sequence=iter([{}]+[{'failed':True,'failure_reason':'automatic_activation_nac_failed'}]*5+
                      [{'activated':True,'online':True}]*2)
        actions=[]
        def call(action,**body):
            actions.append((action,body))
            return next(sequence) if action=='observe' else {'ok':True}
        with patch.object(self.job,'panel_call',side_effect=call), patch.object(p,'sms_call') as sms, patch.object(p,'reserve_code') as reserve, patch.object(p.time,'sleep'):
            self.job.dashboard_handoff()
        self.assertEqual([body['recovery'] for action,body in actions if action=='restart-activation'],[1,2,3,4,5])
        self.assertEqual(self.job.status['status'],'ready')
        sms.assert_not_called();reserve.assert_not_called()

    def test_ambiguous_terms_write_never_starts_fresh_login(self):
        sequence=iter([{}, {'failed':True,'failure_reason':'automatic_activation_terms_unconfirmed'}])
        actions=[]
        def call(action,**body):
            actions.append(action)
            return next(sequence) if action=='observe' else {'ok':True}
        with patch.object(self.job,'panel_call',side_effect=call):
            with self.assertRaisesRegex(p.PipelineError,'panel_activation_terms_failed'):
                self.job.dashboard_handoff()
        self.assertNotIn('restart-activation',actions)

    def test_confirmed_middle_failures_restart_complete_activation(self):
        for failure in ('automatic_activation_nac_failed','automatic_activation_delegate_refused','automatic_activation_terms_unavailable'):
            with self.subTest(failure=failure):
                self.job.status['operations']={}
                self.job.status.pop('activation_recovery_started',None)
                self.job.status.pop('activation_recovery_round',None)
                sequence=iter([{}, {'failed':True,'failure_reason':failure}, {'activated':True,'online':True}, {'activated':True,'online':True}])
                actions=[]
                def call(action,**body):
                    actions.append(action)
                    return next(sequence) if action=='observe' else {'ok':True}
                with patch.object(self.job,'panel_call',side_effect=call),patch.object(p,'sms_call',return_value='ACCESS_RETRY_GET'),patch.object(p,'reserve_code'),patch.object(p.time,'sleep'):
                    self.job.dashboard_handoff()
                self.assertEqual(actions.count('restart-activation'),1)
                self.assertNotIn('activate-saved',actions)

    def test_unknown_restart_result_cannot_trigger_another_login(self):
        with patch.object(p,'sms_call',return_value='ACCESS_RETRY_GET'),patch.object(self.job,'panel_call',side_effect=p.PipelineError('transport_result_unknown')) as call:
            with self.assertRaisesRegex(p.PipelineError,'transport_result_unknown'): self.job.restart_activation()
            with self.assertRaisesRegex(p.PipelineError,'requires_readback'): self.job.restart_activation()
        call.assert_called_once()

    def test_expired_lease_does_not_block_fresh_login_without_sms(self):
        self.job.cfg['sms']['expires_at']=p.iso(p.time.time()-1)
        self.job.status['account_created']=True
        observations=iter([{'failed':True,'failure_reason':'automatic_activation_nac_failed'}, {'activated':True,'online':True},{'activated':True,'online':True}])
        actions=[]
        def call(action,**body):
            actions.append(action)
            return next(observations) if action=='observe' else {'ok':True}
        with patch.object(p,'sms_call') as sms,patch.object(p,'reserve_code') as reserve,patch.object(self.job,'panel_call',side_effect=call):
            self.job.dashboard_handoff(saved_only=True)
        sms.assert_not_called();reserve.assert_not_called()
        self.assertIn('restart-activation',actions)
        self.assertEqual(self.job.status['status'],'ready')

    def test_expired_number_stops_only_when_apple_requires_sms(self):
        self.job.cfg['sms']['expires_at']=p.iso(p.time.time()-1)
        observations=iter([{}, {'waiting_sms':True,'sms_request_needed':True}])
        def call(action,**body):return next(observations) if action=='observe' else {'ok':True}
        with patch.object(p,'sms_call') as sms,patch.object(p,'reserve_code') as reserve,patch.object(self.job,'panel_call',side_effect=call):
            with self.assertRaisesRegex(p.PipelineError,'activation_sms_expired'):self.job.dashboard_handoff()
        sms.assert_not_called();reserve.assert_not_called()

    def test_actual_sms_challenge_reserves_and_requests_only_once(self):
        with patch.object(p,'sms_call',return_value='ACCESS_RETRY_GET') as sms,patch.object(p,'reserve_code') as reserve,patch.object(self.job,'panel_call',return_value={'ok':True}) as panel:
            self.job.request_activation_sms(2)
            self.job.request_activation_sms(2)
        sms.assert_called_once();reserve.assert_called_once()
        panel.assert_called_once_with('request-sms',recovery=2)

    def test_legacy_completed_restart_advances_without_replaying_it(self):
        self.job.status.update(activation_recovery_started=True,operations={'restart-activation':{'state':'succeeded'}})
        with patch.object(p,'sms_call',return_value='ACCESS_RETRY_GET'),patch.object(self.job,'panel_call',return_value={'ok':True}) as call:
            self.job.restart_activation()
        call.assert_called_once_with('restart-activation',recovery=2)

    def test_saved_failed_worker_with_unknown_write_cannot_restart(self):
        self.job.status['account_created']=True
        with patch.object(self.job,'panel_once') as once,patch.object(self.job,'panel_call',return_value={'failed':True,'gsa_verified':True,'failure_reason':'automatic_activation_terms_unconfirmed'}):
            with self.assertRaisesRegex(p.PipelineError,'requires_readback'):self.job.dashboard_handoff(saved_only=True)
        self.assertEqual([c.args[0] for c in once.call_args_list],['attach'])


if __name__=='__main__': unittest.main()
