import os
os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'cloudflare-classification-tests-only'
os.environ['TOKEN_ENC_SECRET'] = 'cloudflare-classification-tests-only'

import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from config import DISCORD_API
from app import api, worker
import app.discord_oauth
from app.discord_client import Discord, is_credential_rejection
from app.models import Account, Base, Log, Query, SessionLocal, User, engine, utcnow

BLOCK = {'error':'BLOCKED_BY_CLOUDFLARE','http_status':403,'source':'edge','auth_failure':False}
AUTH = {'error':401,'http_status':401,'source':'upstream','auth_failure':True}
HTML = '<html><title>Access denied</title>Cloudflare <span class="cf-error-code">1010</span> FICTIONAL_PRIVATE</html>'

class ClassificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pass
    def tearDown(self):
        pass
    def response(self, status, body, headers=None, url=None):
        response = MagicMock(status=status,headers=headers or {'Content-Type':'application/json'},url=url or DISCORD_API+'/users/@me')
        response.text = AsyncMock(return_value=body if isinstance(body,str) else json.dumps(body))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        return context
    async def request(self, status, body, headers=None, url=None):
        client = Discord('fictional-classification-token')
        client.session = MagicMock()
        client.session.request.return_value=self.response(status,body,headers,url)
        with patch('app.discord_client.asyncio.sleep',new_callable=AsyncMock) as sleep:
            result=await client.me()
        client.session.request.assert_called_once()
        sleep.assert_not_awaited()
        return client,result
    async def test_cloudflare_html_403_and_401_are_not_credential_failures(self):
        for status in (403,401):
            client,result=await self.request(status,HTML,{'Content-Type':'text/html','Server':'cloudflare'})
            self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')
            self.assertEqual(result['http_status'],status)
            self.assertEqual(result['cloudflare_code'],1010)
            self.assertFalse(is_credential_rejection(result))

            self.assertNotIn('FICTIONAL_PRIVATE',str(result))
    async def test_cloudflare_json_1010_and_challenge_are_not_authentication(self):
        for status,body,headers in [
            (403,{'code':1010,'message':'blocked'},{'Content-Type':'application/json','Server':'cloudflare'}),
            (200,{'code':1010,'message':'blocked'},{'Content-Type':'application/json'}),
            (200,HTML,{'Content-Type':'text/html','Server':'cloudflare'}),
            (200,'<html>challenge</html>',{'Content-Type':'text/html','cf-mitigated':'challenge'}),
        ]:
            client,result=await self.request(status,body,headers)
            self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')

    async def test_success_status_without_identity_is_not_accepted_as_valid(self):
        for body in ({}, [], {'message':'not an account'}, {'id':''}):
            client,result=await self.request(200,body)
            self.assertEqual(result['error'],'IDENTITY_UNCONFIRMED')
            self.assertFalse(is_credential_rejection(result))

    async def test_success_payload_cannot_forge_authentication_evidence(self):
        client,result=await self.request(200,{'error':401,'source':'upstream','auth_failure':True})
        self.assertFalse(is_credential_rejection(result))

    async def test_json_1010_without_branding_is_not_invalid_and_bodies_are_not_logged(self):
        with self.assertLogs('autopost.discord',level='INFO') as logs:
            client,result=await self.request(403,{'code':1010,'message':'FICTIONAL_PRIVATE'})
        self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')

        self.assertNotIn('FICTIONAL_PRIVATE','\n'.join(logs.output)+str(result))
    async def test_discord_auth_code_remains_invalid_even_with_cloudflare_headers(self):
        client,result=await self.request(401,{'message':'401: Unauthorized','code':40001},{'Content-Type':'application/json','Server':'cloudflare','CF-Ray':'fixture'})
        self.assertTrue(is_credential_rejection(result))
        self.assertEqual(client.last_response_source,'upstream')
    async def test_discord_authentication_codes_are_preserved(self):
        for code in (40001,50014):
            pass
            _,result=await self.request(400,{'message':'authentication rejected','code':code})
            self.assertTrue(is_credential_rejection(result))
            self.assertEqual(result['http_status'],400)
            self.assertEqual(result['discord_code'],code)
    async def test_plain_401_and_different_origin_are_unconfirmed(self):
        for body,headers,url in [
            ('<html>Unauthorized</html>',{'Content-Type':'text/html'},None),
            ({'message':'Unauthorized','code':0},{'Content-Type':'application/json'},'https://proxy.invalid/users/@me'),
            ('malformed',{'Content-Type':'application/json'},None),
        ]:
            client,result=await self.request(401,body,headers,url)
            self.assertEqual(result['error'],'AUTH_UNCONFIRMED')

    async def test_401_without_specific_authentication_code_is_unconfirmed_without_retry(self):
        for code in (0, None, '40001', True, 50001):
            body={'message':'Unauthorized', 'code':code}
            client,result=await self.request(401,body)
            self.assertEqual(result['error'],'AUTH_UNCONFIRMED')
            self.assertFalse(is_credential_rejection(result))
            self.assertEqual(result['http_status'],401)
            client.session.request.assert_called_once()

    async def test_endpoint_permissions_and_rate_limits_are_not_invalid_credentials(self):
        for status,body in [(403,{'message':'Missing Access','code':50001}),(403,{'message':'Missing Permissions','code':50013}),(429,{'retry_after':1000000})]:
            client,result=await self.request(status,body)
            self.assertEqual(result['error'],status)
            self.assertFalse(is_credential_rejection(result))

    async def test_explicit_later_check_uses_its_own_upstream_response(self):
        client,result=await self.request(401,{'message':'401: Unauthorized','code':0})
        self.assertFalse(is_credential_rejection(result))
        self.assertEqual(result['error'],'AUTH_UNCONFIRMED')
        client.session.request.return_value=self.response(200,{'id':'fixture-user'})
        fresh=await client.me()
        self.assertEqual(fresh['id'],'fixture-user')
        self.assertFalse(is_credential_rejection(fresh))
        self.assertEqual(client.session.request.call_count,2)
    async def test_block_during_typing_prevents_the_message_request(self):
        client=Discord('fictional-send-credential')
        client._req=AsyncMock(return_value=dict(BLOCK))
        with patch('app.discord_client.asyncio.sleep',new_callable=AsyncMock) as sleep:
            result=await client.send('fixture-channel','fixture-message')
        self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')
        client._req.assert_awaited_once_with('POST','/channels/fixture-channel/typing')
        sleep.assert_not_awaited()
    async def test_blocked_channel_metadata_never_reaches_send_or_claim(self):
        client=MagicMock()
        client.__aenter__=AsyncMock(return_value=client)
        client.__aexit__=AsyncMock(return_value=False)
        client.get_channel=AsyncMock(return_value=dict(BLOCK))
        client.send=AsyncMock()
        cfg={'id':1,'type':'auto','targets':[{'account_id':1}],'content':'fixture','embed':{},'channel_id':'fixture-channel','channel_name':'fixture'}
        with patch.object(worker,'Discord',return_value=client),patch.object(worker,'_load_acc',return_value={'label':'fixture','user':'fixture','token':'fictional','proxy':''}),patch.object(worker,'_claim_account_channel') as claim:
            self.assertEqual(await worker._post_once(cfg,0),worker._ROUTE_BLOCKED)
        client.send.assert_not_awaited();claim.assert_not_called()

class StatusAndWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db=SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):self.db.execute(table.delete())
        self.owner=User(username='classification-owner',password_hash='fixture',is_admin=True)
        self.db.add(self.owner);self.db.flush()
        self.account=Account(owner_id=self.owner.id,label='fixture',token_enc=api._enc_token('fictional-saved-token'),token_valid=True,token_checked_at=utcnow()-timedelta(minutes=10),keep_online=0)
        self.db.add(self.account);self.db.commit()
        self.original_cipher=self.account.token_enc;self.original_checked=self.account.token_checked_at
    def tearDown(self):self.db.close()
    def client(self,result):
        client=MagicMock();client.__aenter__=AsyncMock(return_value=client);client.__aexit__=AsyncMock(return_value=False);client.me=AsyncMock(return_value=result)
        return client
    async def test_api_blocks_and_cached_results_do_not_change_stored_validity(self):
        for result in [BLOCK,{'error':403},{'error':401,'source':'cache','auth_failure':False}]:
            with patch.object(api,'Discord',return_value=self.client(result)):
                response=await api.validate_account(self.account.id,self.owner,self.db)
            self.assertIsNone(response['token_valid'])
            self.db.refresh(self.account)
            self.assertTrue(self.account.token_valid)
            self.assertEqual(self.account.token_checked_at,self.original_checked)
            self.assertEqual(self.account.token_enc,self.original_cipher)
    async def test_401_code_zero_preserves_account_and_stops_worker_without_retry(self):
        from app.discord_client import _classify_http_error
        unconfirmed=_classify_http_error(401, {'Content-Type':'application/json'},
            '{"message":"401: Unauthorized","code":0}', DISCORD_API+'/users/@me')
        client=self.client(unconfirmed)
        with patch.object(api,'Discord',return_value=client):
            response=await api.validate_account(self.account.id,self.owner,self.db)
        self.assertIsNone(response['token_valid'])
        snapshot=worker._load_acc(self.account.id)
        with patch.object(worker,'Discord',return_value=client),patch.object(worker,'_log'):
            result=await worker._validate_token(snapshot,1)
        self.assertEqual(result,worker._ROUTE_BLOCKED)
        self.db.refresh(self.account)
        self.assertIsNone(self.account.token_valid)
        self.assertGreater(self.account.token_checked_at,self.original_checked)
        self.assertEqual(self.account.token_enc,self.original_cipher)
        self.assertEqual(client.me.await_count,2)  # one call per explicit operation

    async def test_fetch_failures_update_only_auth_status_without_an_extra_request(self):
        from fastapi import HTTPException
        from app.discord_client import _classify_http_error
        unknown = _classify_http_error(401, {'Content-Type':'application/json'},
            '{"message":"Unauthorized","code":0}', DISCORD_API+'/users/@me/guilds')
        for operation, method, arguments in [
            (api.fetch_guilds, 'get_guilds', (self.account.id,)),
            (api.fetch_channels, 'get_channels', (self.account.id, '12345')),
            (api.sync_account_profile, 'me', (self.account.id,)),
        ]:
            for result, expected in [(AUTH, False), (unknown, None), (BLOCK, True), ({'error':403}, True)]:
                self.account.token_valid=True
                self.account.token_checked_at=self.original_checked
                self.db.commit()
                client=self.client(result)
                setattr(client, method, AsyncMock(return_value=result))
                with patch.object(api, 'Discord', return_value=client):
                    with self.assertRaises(HTTPException):
                        await operation(*arguments, self.owner, self.db)
                getattr(client, method).assert_awaited_once()
                self.db.refresh(self.account)
                self.assertIs(self.account.token_valid, expected)
                self.assertEqual(self.account.token_enc, self.original_cipher)
                self.assertEqual(self.account.label, 'fixture')
                self.assertFalse(self.account.keep_online)

    async def test_unknown_failure_cannot_overwrite_replaced_token_or_newer_observation(self):
        from app.account_status import record_auth_observation
        unknown={'error':'AUTH_UNCONFIRMED','http_status':401}
        started=utcnow()
        self.account.token_checked_at=started+timedelta(seconds=1)
        self.db.commit()
        self.assertFalse(record_auth_observation(self.db, self.account.id, self.original_cipher, unknown, started))
        self.account.token_enc=api._enc_token('fictional-new-token')
        self.account.token_checked_at=self.original_checked
        self.db.commit()
        self.assertFalse(record_auth_observation(self.db, self.account.id, self.original_cipher, unknown, started))
        self.db.refresh(self.account)
        self.assertTrue(self.account.token_valid)

    async def test_unconfirmed_failure_cannot_clear_a_confirmed_rejection(self):
        from app.account_status import record_auth_observation
        self.account.token_valid=False
        self.db.commit()
        self.assertFalse(record_auth_observation(self.db, self.account.id, self.original_cipher,
            {'error':'AUTH_UNCONFIRMED','http_status':401}, utcnow()))
        self.db.refresh(self.account)
        self.assertFalse(self.account.token_valid)
        self.assertEqual(self.account.token_checked_at, self.original_checked)

    async def test_api_genuine_authentication_rejection_marks_invalid(self):
        with patch.object(api,'Discord',return_value=self.client(dict(AUTH))):
            response=await api.validate_account(self.account.id,self.owner,self.db)
        self.assertFalse(response['token_valid'])
        self.db.refresh(self.account);self.assertFalse(self.account.token_valid)
    async def test_worker_records_only_current_confirmed_credential_rejection(self):
        snapshot=worker._load_acc(self.account.id)
        with patch.object(worker,'Discord',return_value=self.client(dict(AUTH))),patch.object(worker,'_log'):
            result=await worker._validate_token(snapshot,1)
        self.assertEqual(result,worker._INVALID_TOKEN)
        self.db.refresh(self.account);self.assertFalse(self.account.token_valid)
    async def test_late_rejection_cannot_invalidate_replacement(self):
        snapshot=worker._load_acc(self.account.id)
        self.account.token_enc=api._enc_token('fictional-replacement-token');self.account.token_valid=True;self.db.commit()
        with patch.object(worker,'Discord',return_value=self.client(dict(AUTH))),patch.object(worker,'_log'):
            await worker._validate_token(snapshot,1)
        self.db.refresh(self.account);self.assertTrue(self.account.token_valid)
    async def test_newer_validation_of_same_credential_is_preserved(self):
        snapshot=worker._load_acc(self.account.id);started=utcnow()-timedelta(minutes=1)
        self.account.token_checked_at=utcnow();self.db.commit()
        worker._record_credential_rejection(snapshot,dict(AUTH),started)
        self.db.refresh(self.account);self.assertTrue(self.account.token_valid)
    async def test_persistence_failure_does_not_turn_rejection_into_success(self):
        snapshot=worker._load_acc(self.account.id)
        with patch.object(worker,'Discord',return_value=self.client(dict(AUTH))),patch.object(worker,'_log'),patch.object(worker,'SessionLocal',side_effect=RuntimeError('FICTIONAL_PRIVATE')),self.assertLogs(worker.log,level='WARNING') as logs:
            result=await worker._validate_token(snapshot,1)
        self.assertEqual(result,worker._INVALID_TOKEN)
        self.assertNotIn('FICTIONAL_PRIVATE','\n'.join(logs.output))
    async def test_network_failure_does_not_send_or_speed_up_retry(self):
        query=Query(channel_id='fixture-channel',channel_name='fixture',query_type='auto',content='Saved message',bypass_data=json.dumps([{'account_id':self.account.id}]),status='active',delay_min=20)
        self.db.add(query);self.db.commit()
        client=self.client({'error':'NETWORK'});client.send=AsyncMock()
        with patch.object(worker,'Discord',return_value=client),patch.object(worker.asyncio,'sleep',new_callable=AsyncMock,side_effect=asyncio.CancelledError) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await worker.run_query_loop(query.id)
        client.me.assert_awaited_once();client.send.assert_not_awaited()
        sleep.assert_awaited_once_with(1200.0)
        self.db.expire_all()
        self.assertEqual(self.db.get(Query,query.id).status,'active')
        self.assertTrue(self.db.get(Account,self.account.id).token_valid)
    async def test_worker_block_pauses_query_without_disabling_account_or_retrying(self):
        query=Query(channel_id='fixture-channel',channel_name='fixture',query_type='auto',content='Saved message',bypass_data=json.dumps([{'account_id':self.account.id}]),status='active',delay_min=20)
        self.db.add(query);self.db.commit();saved_targets=query.bypass_data
        client=self.client(dict(BLOCK));client.send=AsyncMock()
        with patch.object(worker,'Discord',return_value=client):
            await asyncio.wait_for(worker.run_query_loop(query.id),timeout=2)
        self.db.expire_all()
        account=self.db.get(Account,self.account.id);current=self.db.get(Query,query.id)
        self.assertTrue(account.token_valid);self.assertEqual(account.token_enc,self.original_cipher)
        self.assertEqual(account.token_checked_at,self.original_checked)
        self.assertEqual(current.status,'stopped');self.assertEqual(current.content,'Saved message')
        self.assertEqual(current.bypass_data,saved_targets)
        self.assertEqual(self.db.query(Account).count(),1);self.assertEqual(self.db.query(Query).count(),1)
        client.me.assert_awaited_once();client.send.assert_not_awaited()
        messages=[row.message for row in self.db.query(Log).all()]
        self.assertTrue(any('dijeda' in m for m in messages))
        self.assertFalse(any('token tidak valid' in m.lower() for m in messages))

if __name__=='__main__':unittest.main()
