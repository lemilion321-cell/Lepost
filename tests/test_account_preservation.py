import json
import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'account-removal-tests-only'
os.environ['TOKEN_ENC_SECRET'] = 'account-removal-tests-only'
from fastapi import HTTPException
from app import api, worker
from app.auto_reply import AutoReplyInput, AutoReplySetting, get_settings, save_settings
from app.discord_client import Discord
from app.models import Account, Base, Log, Query, SessionLocal, User, UserLicense, engine, utcnow


class AccountPreservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.owner = User(id=1, username='owner-fixture', password_hash='test')
        self.other = User(id=2, username='other-fixture', password_hash='test', is_admin=True)
        self.db.add_all([self.owner,self.other]); self.db.flush()
        self.db.add(UserLicense(user_id=1,max_accounts=3,max_queries=100,allow_dashboard=True,
                               allow_bypass=True,allow_auto_reply=True,expires_at=utcnow()+timedelta(days=7)))
        self.accounts = [Account(id=aid,owner_id=1 if aid<4 else 2,label=f'Fixture {aid}',
                         token_enc=api._enc_token('fictional-token'),keep_online=1,rpc_json='{"enabled":true}') for aid in range(1,5)]
        self.db.add_all(self.accounts)
        self.auto = Query(id=10,query_type='auto',channel_id='123456',channel_name='auto',
                          bypass_data=json.dumps([{'account_id':1,'content':'Saved auto message'}]),
                          content='Saved auto message',status='active')
        self.bypass = Query(id=11,query_type='bypass',channel_id='123457',channel_name='bypass',
                            bypass_data=json.dumps([{'account_id':aid,'content':f'Saved message {aid}'} for aid in (1,2,3)]),
                            delay_min=120,status='active')
        self.unrelated = Query(id=20,query_type='auto',channel_id='123458',bypass_data='[{"account_id":4}]',status='active')
        self.db.add_all([self.auto,self.bypass,self.unrelated]); self.db.flush()
        self.db.add_all([Log(query_id=10,level='SUCCESS',message='Old success'),Log(query_id=11,level='ERROR',message='Old error'),
                         Log(query_id=20,level='SUCCESS',message='Other customer log'),
                         AutoReplySetting(account_id=1,enabled=True,message='Saved auto reply')])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def remove(self, aid=1, request=None):
        return await api.del_account(aid, request=request,user=self.owner,db=self.db)

    async def test_removal_preserves_queries_messages_logs_statistics_and_other_customer(self):
        raw = self.bypass.bypass_data
        before = api.get_stats(self.owner,self.db)
        result = await self.remove()
        self.assertEqual(result['preserved_queries'],2)
        self.assertEqual(self.db.query(Query).count(),3)
        self.assertEqual(self.db.query(Log).count(),3)
        self.assertEqual(self.bypass.bypass_data,raw)
        self.assertEqual(self.auto.content,'Saved auto message')
        self.assertEqual(self.auto.status,'stopped');self.assertEqual(self.bypass.status,'stopped')
        self.assertEqual(self.unrelated.status,'active')
        after = api.get_stats(self.owner,self.db)
        for key in ('total_posts','failed','posts_24h','success_rate','scheduled'):
            self.assertEqual(after[key],before[key],key)
        self.assertEqual({q['id'] for q in api.list_queries(self.owner,self.db)},{10,11})
        self.assertEqual({a['id'] for a in api.list_accounts(self.owner,self.db)},{2,3})
        self.assertEqual(api._user_account_count(self.db,1),2)
        removed = self.db.get(Account,1)
        self.assertIsNotNone(removed.deleted_at)
        self.assertEqual(removed.token_enc,'');self.assertEqual(removed.keep_online,0)
        self.assertEqual(removed.rpc_json,'{}')
        self.assertFalse(self.db.get(AutoReplySetting,1).enabled)
        self.assertIsNone(worker._load_acc(1));self.assertIsNone(worker._load_acc_presence(1))

    async def test_active_picker_excludes_removed_account_but_its_messages_remain_readable(self):
        await self.remove()
        out = {q['id']:q for q in api.list_queries(self.owner,self.db)}
        self.assertEqual(out[10]['bypass_data'],[]);self.assertFalse(out[10]['can_start'])
        self.assertEqual([t['account_id'] for t in out[11]['bypass_data']],[2,3])
        self.assertTrue(out[11]['can_start'])
        self.assertEqual(out[11]['removed_accounts'],[{'account_id':1,'content':'Saved message 1','label':'Fixture 1'}])
        with self.assertRaises(HTTPException):
            api._get_query(self.db,10,self.other)
        self.assertEqual([q['id'] for q in api.list_queries(self.other,self.db)],[20])

    async def test_deleting_last_accounts_keeps_drafts_and_all_log_totals(self):
        for aid in (1,2,3):
            await self.remove(aid)
        self.assertEqual(api.list_accounts(self.owner,self.db),[])
        out=api.list_queries(self.owner,self.db)
        self.assertEqual(len(out),2)
        self.assertTrue(all(not q['can_start'] for q in out))
        self.assertEqual(api.get_stats(self.owner,self.db)['total_posts'],1)
        self.assertEqual(api._user_query_count(self.db,1),2)
        self.assertEqual(self.db.query(Log).count(),3)

    async def test_restart_requires_enough_live_accounts_and_worker_only_uses_live_targets(self):
        await self.remove()
        with self.assertRaises(HTTPException) as denied:
            api.update_query(10,api.QueryPatch(status='active'),self.owner,self.db)
        self.assertEqual(denied.exception.status_code,400)
        self.db.rollback()
        api.update_query(11,api.QueryPatch(status='active'),self.owner,self.db)
        config=worker._load_cfg(11)
        self.assertEqual([t['account_id'] for t in config['targets']],[2,3])
        self.assertTrue(worker._posting_allowed(11))
        await self.remove(2)
        self.assertFalse(worker._posting_allowed(11))
        with self.assertRaises(HTTPException):
            api.update_query(11,api.QueryPatch(status='active'),self.owner,self.db)
        self.db.rollback()

    async def test_edit_keeps_removed_messages_and_rejects_archived_or_foreign_targets(self):
        await self.remove()
        api.update_query(11,api.QueryPatch(bypass_data=[api.TargetIn(account_id=2,content='Edited 2'),api.TargetIn(account_id=3,content='Edited 3')]),self.owner,self.db)
        saved=json.loads(self.bypass.bypass_data)
        self.assertIn({'account_id':1,'content':'Saved message 1'},saved)
        for aid in (1,4):
            with self.assertRaises(HTTPException):
                api.update_query(11,api.QueryPatch(bypass_data=[api.TargetIn(account_id=aid)]),self.owner,self.db)
            self.db.rollback()

    async def test_removed_account_releases_quota_without_rebinding_old_queries(self):
        await self.remove()
        dc=AsyncMock()
        dc.__aenter__.return_value=dc
        dc.me.return_value={'id':'fixture-new-id','username':'replacement'}
        with patch('app.api.Discord',return_value=dc):
            result=await api.add_account(api.AccountIn(label='Replacement',token='fictional-replacement-token'),self.owner,self.db)
        self.assertEqual(api._user_account_count(self.db,1),3)
        self.assertNotEqual(result['id'],1)
        self.assertEqual(json.loads(self.auto.bypass_data)[0]['account_id'],1)
        self.assertEqual(self.auto.status,'stopped')

    async def test_archived_account_cannot_validate_edit_presence_or_auto_reply(self):
        await self.remove()
        with patch('app.api.Discord') as discord:
            for action in (
                lambda: api.validate_account(1,self.owner,self.db),
                lambda: api.patch_account(1,api.AccountPatch(token='fictional-token'),self.owner,self.db),
                lambda: api.update_presence(1,api.PresenceIn(),self.owner,self.db),
            ):
                with self.assertRaises(HTTPException) as denied:
                    await action()
                self.assertEqual(denied.exception.status_code,404)
            discord.assert_not_called()
        with self.assertRaises(HTTPException):
            get_settings(1,self.owner,self.db)
        with self.assertRaises(HTTPException):
            save_settings(1,AutoReplyInput(enabled=True,message='test'),self.owner,self.db)

    async def test_foreign_or_inconsistent_reference_cannot_be_deleted(self):
        with self.assertRaises(HTTPException):
            await self.remove(4)
        self.bypass.bypass_data='[{"account_id":1},{"account_id":4}]'
        self.db.commit()
        with self.assertRaises(HTTPException) as error:
            await self.remove()
        self.assertEqual(error.exception.status_code,409)
        self.assertIsNone(self.db.get(Account,1).deleted_at)
        self.assertEqual(self.auto.status,'active')
        self.assertEqual(self.db.query(Log).count(),3)

    async def test_deletion_cancels_affected_worker_only(self):
        import asyncio
        gate=asyncio.Event()
        pending=asyncio.create_task(gate.wait())
        other=asyncio.create_task(gate.wait())
        request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(tasks={10:pending,20:other})))
        try:
            await self.remove(request=request)
            self.assertTrue(pending.cancelled())
            self.assertFalse(other.cancelled())
            self.assertNotIn(10,request.app.state.tasks)
            self.assertIn(20,request.app.state.tasks)
        finally:
            other.cancel();await asyncio.gather(other,return_exceptions=True)

    async def test_send_is_cancelled_if_account_removed_during_typing_wait(self):
        dc=Discord('fictional-token')
        with patch.object(dc,'_req',new=AsyncMock(return_value={})) as request, \
             patch('app.discord_client.asyncio.sleep',new=AsyncMock()), \
             patch('app.discord_client.Discord.trigger_typing',new=AsyncMock()):
            allowed=iter((True,False))
            result=await dc.send('123456','Saved message',can_send=lambda:next(allowed))
        self.assertEqual(result['error'],'CANCELLED')
        self.assertEqual(request.await_count,1)
        self.assertEqual(request.await_args.args[1],'/channels/123456/typing')
