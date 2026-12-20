"""Provider error metadata is observable without credentials or request changes."""
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL','sqlite://')
os.environ.setdefault('JWT_SECRET','rejection-evidence-tests-only')
from fastapi import HTTPException
from app import api
from app.discord_client import Discord, _classify_http_error
from app.token_diagnostics import response_error_code, route_name, trace_context, trace_http
from config import DISCORD_API


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    def response(self,status,body,path):
        response=MagicMock(status=status,headers={'Content-Type':'application/json'},url=DISCORD_API+path)
        response.text=AsyncMock(return_value=json.dumps(body))
        context=MagicMock();context.__aenter__=AsyncMock(return_value=response)
        context.__aexit__=AsyncMock(return_value=False)
        session=MagicMock();session.request.return_value=context
        return session,response

    def records(self,logs):
        return [json.loads(line.split('HTTP_TRACE ',1)[1]) for line in logs.output]

    async def test_response_codes_are_logged_without_changing_classification_or_retrying(self):
        for code in (0,40001,40002,50014):
            body={'code':code,'message':'PRIVATE_RESPONSE_TEXT'}
            client=Discord('PRIVATE_TOKEN','http://PRIVATE_USER:PRIVATE_PASS@fixture.invalid:8000')
            client.session,response=self.response(401,body,'/users/@me/guilds')
            expected=_classify_http_error(401,response.headers,json.dumps(body),response.url)
            with self.assertLogs('autopost.http_trace','INFO') as logs:
                actual=await client._req('GET','/users/@me/guilds')
            self.assertEqual(actual,expected)
            client.session.request.assert_called_once_with('GET',DISCORD_API+'/users/@me/guilds')
            records=self.records(logs)
            self.assertEqual([r['event'] for r in records],['begin','response'])
            self.assertEqual(records[-1]['response_code'],code)
            self.assertEqual(records[-1]['auth_failure'],expected['auth_failure'])
            self.assertEqual(records[-1]['error_kind'],expected['error'])
            self.assertEqual(records[-1]['request_id'],records[0]['request_id'])
            self.assertEqual(records[-1]['route'],'/users/@me/guilds')
            for secret in ('PRIVATE_TOKEN','PRIVATE_RESPONSE_TEXT','PRIVATE_USER','PRIVATE_PASS','fixture.invalid'):
                self.assertNotIn(secret,'\n'.join(logs.output))

    async def test_cloudflare_json_remains_separate(self):
        client=Discord('PRIVATE_TOKEN')
        client.session,_=self.response(403,{'code':1010,'message':'PRIVATE_BODY'},'/users/@me')
        with self.assertLogs('autopost.http_trace','INFO') as logs:
            result=await client.me()
        self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')
        self.assertEqual(self.records(logs)[-1]['response_code'],1010)
        self.assertFalse(self.records(logs)[-1]['auth_failure'])
        client.session.request.assert_called_once()

    async def test_diagnostic_parser_failure_cannot_replace_provider_error(self):
        client=Discord('PRIVATE_TOKEN')
        client.session,_=self.response(401,{'code':40001,'message':'Unauthorized'},'/users/@me')
        with patch('app.discord_client.response_error_code',side_effect=RuntimeError('PRIVATE_ERROR')):
            result=await client.me()
        self.assertEqual(result['error'],401)
        self.assertEqual(result['discord_code'],40001)
        client.session.request.assert_called_once()

    async def check_account_route(self,channels=False):
        path='/guilds/987654/channels' if channels else '/users/@me/guilds'
        session,_=self.response(401,{'code':40002,'message':'PRIVATE_PROVIDER_MESSAGE'},path)
        made=[]
        def client_factory(token,proxy):
            client=Discord(token,proxy);client.session=session;made.append(client);return client
        async def enter(client):return client
        async def leave(*args):return False
        account=SimpleNamespace(id=9,token_enc='PRIVATE_CIPHER')
        with patch.object(api,'_get_account',return_value=account),patch.object(api,'_dec_token',return_value='PRIVATE_TOKEN'),patch.object(api,'effective_account_proxy',return_value=''),patch.object(api,'Discord',side_effect=client_factory),patch.object(Discord,'__aenter__',enter),patch.object(Discord,'__aexit__',leave):
            with self.assertLogs('autopost.http_trace','INFO') as logs:
                with self.assertRaises(HTTPException) as caught:
                    if channels:
                        await api.fetch_channels(9,'987654',SimpleNamespace(id=1),MagicMock())
                    else:
                        await api.fetch_guilds(9,SimpleNamespace(id=1),MagicMock())
        self.assertEqual(caught.exception.status_code,400)
        record=self.records(logs)[-1]
        self.assertEqual(record['origin'],'account_channels' if channels else 'account_guilds')
        self.assertEqual(record['account_id'],9)
        self.assertEqual(record['response_code'],40002)
        self.assertFalse(record['auth_failure'])
        self.assertEqual(record['route'],'/guilds/:id/channels' if channels else '/users/@me/guilds')
        session.request.assert_called_once_with('GET',DISCORD_API+path)
        self.assertEqual(trace_context(),('unspecified',None))
        self.assertNotIn('PRIVATE_','\n'.join(logs.output))

    async def test_guild_fetch_is_attributed_to_account(self):
        await self.check_account_route()

    async def test_channel_fetch_redacts_id_and_is_attributed_to_account(self):
        await self.check_account_route(channels=True)


class MetadataTests(unittest.TestCase):
    def test_only_bounded_integer_response_codes_are_retained(self):
        for text in ('[]','null','"PRIVATE"','<html>PRIVATE</html>','bad json',
                     '{"code":"PRIVATE"}','{"code":true}','{"code":-1}',
                     '{"code":1000000}','{"code":40001,"pad":"'+'x'*65536+'"}'):
            self.assertIsNone(response_error_code(text))
        self.assertEqual(response_error_code('{"code":40002,"message":"PRIVATE"}'),40002)

    def test_routes_do_not_expose_ids_queries_or_untrusted_paths(self):
        self.assertEqual(route_name('/users/@me/guilds'),'/users/@me/guilds')
        self.assertEqual(route_name('/guilds/987654/channels'),'/guilds/:id/channels')
        for path in (None,'/users/@me/guilds?PRIVATE','https://PRIVATE.invalid/', '/guilds/PRIVATE/channels'):
            self.assertEqual(route_name(path),'other')

    def test_public_trace_helper_also_filters_untrusted_diagnostic_fields(self):
        with self.assertLogs('autopost.http_trace','INFO') as logs:
            trace_http('PRIVATE_TOKEN','response',source='upstream',method='GET',path='/users/@me',
                request_id='123456abcdef',origin='account_guilds',account_id=9,proxy_used=False,
                attempt=0,started_at=time.monotonic(),status=401,
                response_code='PRIVATE_CODE',auth_failure='PRIVATE_AUTH',error_kind='PRIVATE_KIND')
        record=json.loads(logs.output[0].split('HTTP_TRACE ',1)[1])
        for field in ('response_code','auth_failure','error_kind'):
            self.assertNotIn(field,record)
        self.assertNotIn('PRIVATE','\n'.join(logs.output))
