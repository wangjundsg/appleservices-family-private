import unittest
from workbench_handoff import interface_result

class InterfaceReceiptTests(unittest.TestCase):
    def state(self,kind):
        return dict(kind=kind,last_check_ok=True,cookies=['fixture'],scnt='fixture')
    def test_roles_require_different_channels(self):
        session={'login_states':[self.state('icloud_web')]}
        self.assertEqual(('imported','handoff_interfaces_ready'),interface_result('member',session,{}))
        self.assertEqual('pending',interface_result('organizer',session,{})[0])
        session['login_states'].append(self.state('apple_account'))
        self.assertEqual('imported',interface_result('organizer',session,{})[0])
        session['login_states'][0]['last_check_ok']=False
        self.assertNotEqual('imported',interface_result('organizer',session,{})[0])
    def test_backoff_is_pending_and_blocked_is_failure(self):
        recovery={'icloud_web':dict(phase='scheduled',last_error_code='apple_protocol_http_error',last_error='Apple HTTP 503')}
        self.assertEqual(('pending','handoff_icloud_web_http_503'),interface_result('member',{},recovery))
        recovery['icloud_web']['phase']='blocked'
        self.assertEqual('failed',interface_result('member',{},recovery)[0])
    def test_saved_without_credentials_or_unknown_role_never_passes(self):
        for value in ({'login_states':[dict(kind='icloud_web',last_check_ok=True)]},{'login_states':[]}):
            self.assertNotEqual('imported',interface_result('member',value,{})[0])
        self.assertEqual('failed',interface_result('',{}, {})[0])
