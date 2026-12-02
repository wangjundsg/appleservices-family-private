import concurrent.futures
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from workbench_store import Store
from workbench_commerce import import_cards, cards, bind_card, gift_result, authorize_handoff, handoffs, handoff_batches, handoff_result
from workbench_account_query import query
from workbench_handoff import reconcile
from workbench_assets import inventory


class CommerceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root/'ledger')
        for n in range(25):
            self.store.account('a'+str(n), f'person{n}@example.test', 'fixture', 'US' if n%2==0 else 'CN', str(self.root/str(n)),
                {'activationResult':'activated' if n%2==0 else 'failed', 'familyRole':'none', 'phone':f'+1555000{n:04}'}, n+1)

    def family(self, start=0, count=6):
        ids=['a'+str(n) for n in range(start,start+count*2,2)]
        self.store.create_batch('family-request-'+str(start), 'family', count, {}, ids)
        return next(t for b in self.store.batches() for t in b['tasks'] if t['account_id']==ids[0])['id']

    def test_import_atomic_deduplicated_and_public_masked(self):
        code='X'+'A'*15
        self.assertEqual({'added':1,'duplicates':1},import_cards(self.store,code+'\n'+code.lower()))
        self.assertNotIn(code,json.dumps(cards(self.store)))
        with self.assertRaisesRegex(ValueError,'gift_codes_invalid'):
            import_cards(self.store,'X'+'B'*15+'\ninvalid')
        self.assertEqual(1,len(cards(self.store)))

    def test_partial_group_cannot_bind_and_complete_binding_is_stable(self):
        import_cards(self.store,'X'+'A'*15)
        partial=self.family(count=5)
        with self.assertRaisesRegex(ValueError,'family_incomplete'):bind_card(self.store,partial)
        self.store.create_batch('family-complete','family',1,{},['a10'])
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:bind_card(self.store,partial),range(4)))
        self.assertEqual(1,len({r['id'] for r in results}))
        self.assertEqual('a0',results[0]['account_id'])
        gift_result(self.store,partial,'needs_review')
        self.assertEqual('needs_review',bind_card(self.store,partial)['state'])
        self.assertEqual(0,import_cards(self.store,'X'+'A'*15)['added'])

    def test_redeemed_card_never_returns_to_available_or_another_group(self):
        import_cards(self.store,'X'+'A'*15)
        task=self.family(); bind_card(self.store,task)
        gift_result(self.store,task,'redeemed',credit=200,balance=200)
        with self.assertRaisesRegex(ValueError,'gift_binding_invalid'):gift_result(self.store,task,'invalid')
        other=self.family(start=12)
        with self.assertRaisesRegex(ValueError,'gift_pool_empty'):bind_card(self.store,other)

    def test_pages_filters_and_selection_share_one_population(self):
        first=query(self.store,{'size':10,'page':1,'region':'US','activation':'activated'})
        second=query(self.store,{'size':10,'page':2,'region':'US','activation':'activated'})
        selected=query(self.store,{'size':10,'ids':True,'region':'US','activation':'activated'})
        self.assertEqual(13,first['total'])
        self.assertEqual(selected['ids'],[r['id'] for r in first['items']+second['items']])
        self.assertEqual('a24',first['items'][0]['id'])
        self.assertEqual([r['id'] for r in second['items']],query(self.store,{'size':10,'ids':True,'from':2,'to':2,'region':'US','activation':'activated'})['ids'])
        self.assertEqual(2,query(self.store,{'q':'person0@example.test\nperson12@example.test'})['total'])
        self.assertEqual(1,query(self.store,{'q':'+15550000012'})['total'])
        with self.assertRaisesRegex(ValueError,'invalid_account_filter'):query(self.store,{'family':'running'})

    def test_handoff_freezes_ids_and_requires_exact_remote_binding(self):
        with self.store.transaction() as db:
            db.execute("UPDATE accounts SET metadata=json_set(metadata,'$.familyRole','organizer') WHERE id='a0'")
        authorize_handoff(self.store,'manual-request',['a0','a2'])
        authorize_handoff(self.store,'manual-request',['a2','a0'])
        with self.assertRaisesRegex(ValueError,'idempotency_conflict'):authorize_handoff(self.store,'manual-request',['a4'])
        self.assertEqual(2,len(handoffs(self.store)))
        remote=self.root/'remote.sqlite'
        with sqlite3.connect(remote) as db:
            db.executescript('CREATE TABLE runtime_states(id TEXT,data_json TEXT);CREATE TABLE apple_accounts(id TEXT,data_json TEXT);CREATE TABLE icloud_sessions(id TEXT,data_json TEXT);')
            db.execute('INSERT INTO apple_accounts VALUES(?,?)',('remote0',json.dumps({'apple_id':'person0@example.test'})))
            db.execute('INSERT INTO runtime_states VALUES(?,?)',('device-source:remote0',json.dumps({'account_id':'remote0','workspace_id':'a0','apple_id':'person0@example.test'})))
            db.execute('INSERT INTO apple_accounts VALUES(?,?)',('remote2',json.dumps({'apple_id':'wrong@example.test'})))
            db.execute('INSERT INTO runtime_states VALUES(?,?)',('device-source:remote2',json.dumps({'account_id':'remote2','workspace_id':'a2','apple_id':'person2@example.test'})))
        db.close()
        self.store.save_profile({'handoff':{'databasePath':str(remote)}})
        reconcile(self.store)
        self.assertEqual('pending',next(r for r in handoffs(self.store) if r['account_id']=='a0')['state'])
        with sqlite3.connect(remote) as db:
            db.execute("UPDATE runtime_states SET data_json=json_set(data_json,'$.family_role','organizer') WHERE id='device-source:remote0'")
        db.close()
        handoff_result(self.store,'a0','imported','handoff_binding_confirmed','remote0')
        reconcile(self.store)
        self.assertEqual('pending',next(r for r in handoffs(self.store) if r['account_id']=='a0')['state'], 'binding alone is not configured')
        self.assertEqual(0,handoff_batches(self.store)[0]['counts']['succeeded'])
        states_ready=[{'kind':kind,'last_check_ok':True,'cookies':['fixture'],'scnt':'fixture'} for kind in ('icloud_web','apple_account')]
        with sqlite3.connect(remote) as db:
            db.execute('INSERT INTO icloud_sessions VALUES(?,?)',('session0',json.dumps({'account_id':'remote0','apple_id':'person0@example.test','login_states':states_ready})))
        db.close()
        before=remote.read_bytes();reconcile(self.store)
        states={r['account_id']:r['state'] for r in handoffs(self.store)}
        self.assertEqual({'a0':'imported','a2':'pending'},states)
        self.assertEqual(before,remote.read_bytes())
        self.assertEqual(1,query(self.store,{'handoff':'imported'})['total'])
        batch=handoff_batches(self.store)[0]
        self.assertEqual(1,batch['counts']['succeeded'])
        self.assertEqual(1,batch['counts']['running'])

    def test_restore_quarantines_unused_cards_and_pending_exports(self):
        from workbench_backup import Backups
        import_cards(self.store,'X'+'A'*15)
        authorize_handoff(self.store,'manual-restore',['a0'])
        backups=Backups(self.store,self.root/'backups')
        original=backups.create()
        backups.restore(original,offline=True)
        self.assertEqual('needs_review',cards(self.store)[0]['state'])
        self.assertEqual('failed',handoffs(self.store)[0]['state'])
        reconcile(self.store)
        self.assertEqual('failed',handoffs(self.store)[0]['state'])
        self.assertEqual(2,len(backups.list()))

    def test_commerce_receipts_backed_up_but_temporary_code_and_log_excluded(self):
        base=self.root/'asset';(base/'workbench-commerce').mkdir(parents=True)
        for name in ['receipt.jsonl','receipt.jsonl.log','gift-code.private']:
            (base/'workbench-commerce'/name).write_text('fixture')
        self.assertEqual(['workbench-commerce/receipt.jsonl'],list(inventory(base,set(),('workbench-commerce',))))


if __name__=='__main__': unittest.main()
