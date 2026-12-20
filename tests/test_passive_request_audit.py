"""Offline request tracing: attribution/privacy, unchanged calls and results."""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'passive-audit-fixture')
from app import api
from app.discord_client import Discord, GatewayClient
from app.token_diagnostics import trace_scope, trace_context, token_reference
from config import DISCORD_API


class PassiveRequestAuditTests(unittest.IsolatedAsyncioTestCase):
    def client(self, status=200, body=None, path='/users/@me'):
        self.secret = 'FICTIONAL_PRIVATE_TOKEN'
        self.proxy = 'http://PRIVATE_USER:PRIVATE_PASS@proxy.invalid:8000'
        client = Discord(self.secret, self.proxy)
        response = MagicMock(status=status, headers={'Content-Type': 'application/json'},
                             url=DISCORD_API + path)
        response.text = AsyncMock(return_value=json.dumps(body if body is not None else {'id': '123'}))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        client.session = MagicMock()
        client.session.request.return_value = context
        return client

    def records(self, output):
        return [json.loads(line.split('HTTP_TRACE ', 1)[1]) for line in output]

    async def test_success_is_logged_without_extra_requests_or_private_payload(self):
        with trace_scope('account_presence', 4):
            client = self.client()
        with self.assertLogs('autopost.http_trace', 'INFO') as logs:
            result = await client._req('PATCH', '/users/@me/settings', json={'custom_status': 'PRIVATE_BODY'})
        self.assertEqual(result, {'id': '123'})
        client.session.request.assert_called_once_with(
            'PATCH', DISCORD_API+'/users/@me/settings', json={'custom_status': 'PRIVATE_BODY'})
        records = self.records(logs.output)
        self.assertEqual([r['event'] for r in records], ['begin', 'response'])
        self.assertEqual(records[1]['status'], 200)
        self.assertEqual(records[0]['request_id'], records[1]['request_id'])
        self.assertEqual(records[0]['account_id'], 4)
        self.assertEqual(records[0]['origin'], 'account_presence')
        self.assertEqual(records[0]['transport'], 'proxy')
        self.assertEqual(records[0]['token_ref'], token_reference(self.secret))
        for private in [self.secret, self.proxy, 'PRIVATE_BODY', 'PRIVATE_PASS', 'proxy.invalid']:
            self.assertNotIn(private, '\n'.join(logs.output))

    async def test_auth_failure_is_logged_once_and_not_retried(self):
        client = self.client(401, {'code': 40001, 'message': 'Unauthorized'})
        with self.assertLogs('autopost.http_trace', 'INFO') as logs:
            result = await client.me()
        self.assertTrue(result['auth_failure'])
        self.assertEqual(self.records(logs.output)[-1]['status'], 401)
        client.session.request.assert_called_once()

    async def test_logging_failure_cannot_change_result(self):
        client = self.client()
        with patch('app.discord_client.trace_http', side_effect=RuntimeError('PRIVATE_LOG_ERROR')):
            self.assertEqual(await client.me(), {'id': '123'})
        client.session.request.assert_called_once()

    async def test_network_exception_has_no_sensitive_exception_text(self):
        client = self.client()
        client.session.request.side_effect = OSError('PRIVATE_EXCEPTION')
        with self.assertLogs('autopost.http_trace', 'INFO') as logs:
            result = await client.me()
        self.assertEqual(result['error'], 'NETWORK')
        self.assertEqual(self.records(logs.output)[-1]['event'], 'exception')
        self.assertNotIn('PRIVATE_EXCEPTION', '\n'.join(logs.output))
        client.session.request.assert_called_once()

    async def test_cancellation_is_preserved_and_not_retried(self):
        client = self.client()
        client.session.request.side_effect = asyncio.CancelledError()
        with self.assertLogs('autopost.http_trace', 'INFO') as logs:
            with self.assertRaises(asyncio.CancelledError):
                await client.me()
        self.assertEqual(self.records(logs.output)[-1]['event'], 'cancelled')
        client.session.request.assert_called_once()

    async def test_scope_is_task_local_and_resets_after_exception(self):
        async def read(origin, account):
            with trace_scope(origin, account):
                await asyncio.sleep(0)
                return trace_context()
        self.assertEqual(await asyncio.gather(read('account_replace', 4), read('account_validate', 7)),
                         [('account_replace', 4), ('account_validate', 7)])
        with self.assertRaises(ValueError):
            with trace_scope('account_replace', 4):
                raise ValueError()
        self.assertEqual(trace_context(), ('unspecified', None))

    async def test_precheck_attributes_shared_identity_task(self):
        observed = []
        async def identity(*args):
            observed.append(trace_context())
            return {'id': '123', 'username': 'fixture'}
        with patch.object(api, '_account_identity', side_effect=identity):
            result = await api.check_token(api.TokenCheckIn(token='fictional'),
                                          user=MagicMock(id=1), db=MagicMock())
        self.assertTrue(result['valid'])
        self.assertEqual(observed, [('account_precheck', None)])
        self.assertEqual(trace_context(), ('unspecified', None))

    async def test_gateway_terminal_can_be_correlated_without_exposing_token(self):
        gateway = GatewayClient('FICTIONAL_GATEWAY_SECRET')
        with self.assertLogs('autopost.token_flow', 'INFO') as logs:
            gateway._terminal(4004)
        record = json.loads(logs.output[0].split('TOKEN_FLOW ', 1)[1])
        self.assertEqual(record['token_ref'], token_reference(gateway.token))
        self.assertEqual(record['status'], 4004)
        self.assertNotIn(gateway.token, '\n'.join(logs.output))
