import asyncio
import json
import os
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'refactor-tests-only'
os.environ['TOKEN_ENC_SECRET'] = 'refactor-tests-only'

from config import DISCORD_API
from app import discord_client as dc
from app import worker
from app.models import (Account, Base, ProxyConfigurationError, SessionLocal, User,
                        UserLicense, effective_account_proxy, engine, utcnow)
from app.auto_reply import AutoReplySetting


class RestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        dc._denied_credentials.clear()
        dc._gateway_terminal.clear()

    async def result(self, client, status, path='/users/@me'):
        response = MagicMock(status=status, headers={'Content-Type':'application/json'}, url=DISCORD_API+path)
        response.text = AsyncMock(return_value='{"id":"12345","message":"401: Unauthorized","code":0}')
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        client.session = Mock()
        client.session.request.return_value = context
        result = await client._req('GET', path)
        return result

    async def test_identity_401_is_cached(self):
        client = dc.Discord('test-only')
        await self.result(client, 401)
        session = client.session
        self.assertEqual((await client.me())['error'], 401)
        session.request.assert_called_once()
        self.assertEqual(client.last_response_source, 'identity_denial_cache')

    async def test_channel_401_does_not_invalidate_identity(self):
        client = dc.Discord('test-only')
        await self.result(client, 401, '/channels/12345')
        self.assertIsNone(dc._denial_status(client.token))
        self.assertEqual((await self.result(client, 200))['id'], '12345')

    async def test_settings_401_does_not_invalidate_identity(self):
        client = dc.Discord('test-only')
        await self.result(client, 401, '/users/@me/settings')
        self.assertIsNone(dc._denial_status(client.token))

    async def test_403_never_enters_global_cache(self):
        for endpoint in ('/users/@me', '/channels/12345', '/users/@me/settings'):
            client = dc.Discord('test-only')
            self.assertEqual((await self.result(client, 403, endpoint))['error'], 403)
            self.assertIsNone(dc._denial_status(client.token))
            self.assertEqual((await self.result(client, 200))['id'], '12345')

    async def test_logs_do_not_contain_credentials_or_raw_endpoint(self):
        client = dc.Discord('FICTIONAL_SECRET', 'http://private-user:private-pass@proxy.invalid:8000')
        with self.assertLogs(dc.log, level='INFO') as logs:
            await self.result(client, 403, '/webhooks/FICTIONAL_SECRET')
        output = '\n'.join(logs.output)
        self.assertNotIn('FICTIONAL_SECRET', output)
        self.assertNotIn('private-pass', output)
        self.assertNotIn('private-user', output)
        self.assertIn('"transport": "proxy"', output)
        self.assertIn('"endpoint": "/other"', output)

    async def test_network_exception_is_sanitized(self):
        client = dc.Discord('FICTIONAL_SECRET')
        client.session = Mock()
        client.session.request.side_effect = RuntimeError('FICTIONAL_SECRET')
        with self.assertLogs(dc.log, level='INFO') as logs:
            result = await client.me()
        self.assertEqual(result['error'], 'NETWORK')
        self.assertNotIn('FICTIONAL_SECRET', '\n'.join(logs.output) + str(result))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        dc._denied_credentials.clear()
        dc._gateway_terminal.clear()
        self.gateway = dc.GatewayClient('fictional-only')

    def websocket(self, close_code=1000):
        ws = MagicMock(closed=False, close_code=close_code)
        ws.send_str = AsyncMock()
        ws.close = AsyncMock()
        ws.__aiter__.return_value = []
        return ws

    async def test_normal_disconnect_backoff_is_capped(self):
        self.gateway._running = True
        count = 0
        async def connect():
            nonlocal count
            count += 1
            if count == 8:
                self.gateway._running = False
        self.gateway._connect = connect
        with patch.object(dc.asyncio, 'sleep', new=AsyncMock()) as sleep:
            await self.gateway._run()
        self.assertEqual([x.args[0] for x in sleep.await_args_list], [5,10,20,40,60,60,60])

    async def test_exception_also_obeys_backoff(self):
        self.gateway._running = True
        count = 0
        async def connect():
            nonlocal count
            count += 1
            if count == 3:
                self.gateway._running = False
            raise RuntimeError('fictional-only')
        self.gateway._connect = connect
        with patch.object(dc.asyncio, 'sleep', new=AsyncMock()) as sleep:
            await self.gateway._run()
        self.assertEqual([x.args[0] for x in sleep.await_args_list], [5,10])

    async def test_brief_ready_does_not_reset_backoff_forever(self):
        self.gateway._running = True
        count = 0
        async def connect():
            nonlocal count
            count += 1
            self.gateway._connection_ready = True
            self.gateway._ready_since = dc.time.monotonic()
            if count == 4:
                self.gateway._running = False
        self.gateway._connect = connect
        with patch.object(dc.asyncio, 'sleep', new=AsyncMock()) as sleep:
            await self.gateway._run()
        self.assertEqual([x.args[0] for x in sleep.await_args_list], [5,10,20])

    async def test_ready_sends_presence_once(self):
        ws = self.websocket()
        self.gateway.ws = ws
        await self.gateway._handle(ws, {'op':0, 't':'READY', 's':0, 'd':{'session_id':'mock'}})
        ws.send_str.assert_awaited_once()
        self.assertEqual(json.loads(ws.send_str.call_args.args[0])['op'], 3)
        self.assertTrue(self.gateway._ready.is_set())
        self.assertEqual(self.gateway.sequence, 0)

    async def test_hello_resumes_and_owns_heartbeat_task(self):
        self.gateway.session_id = 'mock-session'
        self.gateway.sequence = 9
        ws = self.websocket()
        try:
            await self.gateway._handle(ws, {'op':10, 'd':{'heartbeat_interval':45000}})
            sent = json.loads(ws.send_str.call_args.args[0])
            self.assertEqual(sent['op'], 6)
            self.assertEqual(sent['d']['seq'], 9)
            self.assertIsNotNone(self.gateway._heartbeat_task)
        finally:
            await self.gateway.stop()

    async def test_ready_uses_only_discord_resume_host(self):
        ws = self.websocket()
        self.gateway.ws = ws
        await self.gateway._handle(ws, {'op':0, 't':'READY', 'd':{
            'session_id':'mock', 'resume_gateway_url':'wss://gateway-us-east1-b.discord.gg'}})
        self.assertEqual(self.gateway.resume_gateway_url,
                         'wss://gateway-us-east1-b.discord.gg/?v=10&encoding=json')
        other = dc.GatewayClient('other-only')
        other.ws = self.websocket()
        await other._handle(other.ws, {'op':0, 't':'READY', 'd':{
            'session_id':'mock', 'resume_gateway_url':'wss://attacker.invalid'}})
        self.assertIsNone(other.resume_gateway_url)

    async def test_heartbeat_ack_is_recorded(self):
        self.gateway._heartbeat_ack = False
        await self.gateway._handle(self.websocket(), {'op':11, 'd':None})
        self.assertTrue(self.gateway._heartbeat_ack)

    async def test_reconnect_requests_close_current_socket(self):
        ws = self.websocket()
        await self.gateway._handle(ws, {'op':7, 'd':None})
        ws.close.assert_awaited_once()
        self.assertIsNone(self.gateway.terminal_code)

    async def test_invalid_session_resets_only_nonresumable_state(self):
        for resumable in (True, False):
            self.gateway.session_id = 'mock'
            self.gateway.sequence = 12
            await self.gateway._handle(self.websocket(), {'op':9, 'd':resumable})
            self.assertEqual(self.gateway.session_id, 'mock' if resumable else None)
            self.assertFalse(self.gateway.token_invalid)

    async def test_ack_timeout_closes_socket(self):
        self.gateway._running = True
        self.gateway._heartbeat_interval = 10
        self.gateway._heartbeat_ack = False
        ws = self.websocket()
        with patch.object(dc.asyncio, 'sleep', new=AsyncMock()):
            await self.gateway._heartbeat_loop(ws)
        ws.close.assert_awaited_once()
        ws.send_str.assert_not_awaited()

    async def test_heartbeat_send_failure_closes_socket(self):
        self.gateway._running = True
        self.gateway._heartbeat_interval = 10
        ws = self.websocket()
        ws.send_str.side_effect = RuntimeError('fictional-only')
        with patch.object(dc.asyncio, 'sleep', new=AsyncMock()):
            await self.gateway._heartbeat_loop(ws)
        ws.close.assert_awaited_once()

    async def test_heartbeat_is_cancelled_and_awaited(self):
        self.gateway._heartbeat_task = asyncio.create_task(asyncio.Event().wait())
        task = self.gateway._heartbeat_task
        await asyncio.sleep(0)
        await self.gateway.stop()
        self.assertTrue(task.done())
        self.assertIsNone(self.gateway._heartbeat_task)

    async def test_4004_is_terminal_and_marks_invalid(self):
        self.gateway.on_auth_failure = Mock()
        self.gateway._terminal(4004)
        self.assertTrue(self.gateway.token_invalid)
        self.gateway.on_auth_failure.assert_called_once()
        self.gateway._connect = AsyncMock()
        await self.gateway.start()
        self.gateway._connect.assert_not_awaited()
        self.assertEqual(dc.GatewayClient('fictional-only').terminal_code, 4004)
        self.assertIsNone(dc.GatewayClient('replacement-credential').terminal_code)
        self.assertIsNone(dc._denial_status('fictional-only'))

    async def test_configuration_terminal_is_not_invalid_token(self):
        self.gateway.on_auth_failure = Mock()
        self.gateway._terminal(4014)
        self.assertFalse(self.gateway.token_invalid)
        self.gateway.on_auth_failure.assert_not_called()

    async def test_all_configuration_terminal_codes_stop_without_invalidating(self):
        for code in (4010,4011,4012,4013,4014):
            gateway = dc.GatewayClient('configuration-test-'+str(code))
            gateway.on_auth_failure = Mock()
            gateway._terminal(code)
            gateway._connect = AsyncMock()
            await gateway.start()
            gateway._connect.assert_not_awaited()
            self.assertFalse(gateway.token_invalid)
            gateway.on_auth_failure.assert_not_called()

    async def test_handshake_403_stops_run_without_poisoning_rest(self):
        self.gateway._running = True
        error = dc.aiohttp.WSServerHandshakeError(request_info=None, history=(), status=403)
        self.gateway._connect = AsyncMock(side_effect=error)
        await self.gateway._run()
        self.gateway._connect.assert_awaited_once()
        self.assertFalse(self.gateway.token_invalid)
        self.assertIsNone(dc._denial_status('fictional-only'))

    async def test_close_code_from_websocket_is_handled(self):
        self.gateway._running = True
        ws = self.websocket(close_code=4004)
        ws_context = MagicMock()
        ws_context.__aenter__ = AsyncMock(return_value=ws)
        ws_context.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.ws_connect.return_value = ws_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=False)
        with patch.object(dc.aiohttp, 'ClientSession', return_value=session_context):
            await self.gateway._connect()
        self.assertTrue(self.gateway.token_invalid)
        self.assertFalse(self.gateway._running)


class ProxyTests(unittest.TestCase):
    def context(self, proxy, admin=False, suspended=False, expired=False, entitled=True):
        account = SimpleNamespace(id=9, owner_id=1, proxy=proxy)
        db = Mock()
        db.get.return_value = SimpleNamespace(is_admin=admin, is_suspended=suspended)
        license_row = SimpleNamespace(allow_proxy=entitled,
                        expires_at=utcnow() + timedelta(days=-1 if expired else 1))
        db.query.return_value.filter_by.return_value.first.return_value = license_row
        return db, account

    def test_explicit_direct_needs_no_proxy_lookup(self):
        db, account = self.context('')
        self.assertEqual(effective_account_proxy(db, account), '')
        db.get.assert_not_called()

    def test_valid_http_and_socks_proxy_are_preserved(self):
        for proxy in ('http://user:pass@proxy.invalid:8000', 'socks5://proxy.invalid:1080'):
            db, account = self.context(proxy)
            self.assertEqual(effective_account_proxy(db, account), proxy)

    def test_expired_or_missing_permission_never_falls_back(self):
        for options in ({'expired':True}, {'entitled':False}, {'suspended':True}):
            db, account = self.context('http://proxy.invalid:8000', **options)
            with self.assertRaises(ProxyConfigurationError) as error:
                effective_account_proxy(db, account)
            self.assertEqual(error.exception.status_code, 409)

    def test_invalid_proxy_is_not_converted_to_direct(self):
        for proxy in (' ', 'proxy.invalid:8000', 'http://proxy.invalid:bad', 'ftp://proxy.invalid:21'):
            db, account = self.context(proxy, admin=True)
            with self.assertRaises(ProxyConfigurationError):
                effective_account_proxy(db, account)


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dc._denied_credentials.clear()
        dc._gateway_terminal.clear()
        worker._gateways.clear()
        worker._gateway_locks.clear()
        self.data = dict(token='fictional-only', proxy='', keep_online=1, reply_enabled=True,
                         credential_version='version-1', status='online', custom_text='',
                         custom_emoji='', rpc_json='{}')
        self.events = []
        outer = self
        class Gateway:
            def __init__(self,*args): self.reply_enabled = False
            def update_presence(self,*args): pass
            async def start(self): outer.events.append('start')
            async def stop(self): outer.events.append('stop')
            async def send_presence(self): pass
            async def start_and_wait_ready(self, **kwargs):
                outer.events.append('one_shot')
                return False
        self.factory = patch('app.auto_reply.ReplyGateway', side_effect=Gateway)
        self.mock_factory = self.factory.start()
        self.loader = patch.object(worker, '_load_acc_presence', side_effect=lambda _: dict(self.data))
        self.loader.start()

    async def asyncTearDown(self):
        await worker.stop_all_gateways()
        self.factory.stop()
        self.loader.stop()

    async def test_concurrent_features_share_one_gateway(self):
        await asyncio.gather(*(worker.reconcile_account_gateway(9) for _ in range(10)))
        self.mock_factory.assert_called_once()
        self.assertEqual(self.events, ['start'])

    async def test_actual_auto_reply_manager_reuses_presence_gateway(self):
        from app.auto_reply import auto_reply_manager
        await worker.start_gateway(9)
        db = MagicMock()
        db.query.return_value.filter_by.return_value.all.return_value = [SimpleNamespace(account_id=9)]
        scope = MagicMock()
        scope.__enter__.return_value = db
        with patch('app.auto_reply.SessionLocal', return_value=scope), \
             patch('app.auto_reply.asyncio.sleep', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await auto_reply_manager()
        self.mock_factory.assert_called_once()
        self.assertEqual(self.events, ['start'])

    async def test_disabling_online_keeps_auto_reply_socket(self):
        await worker.start_gateway(9)
        self.data['keep_online'] = 0
        await worker.stop_gateway(9)
        self.assertEqual(self.events, ['start'])
        self.assertTrue(worker._gateways[9].reply_enabled)

    async def test_disabling_both_features_closes_socket(self):
        await worker.start_gateway(9)
        self.data.update(keep_online=0, reply_enabled=False)
        await worker.reconcile_account_gateway(9)
        self.assertEqual(self.events, ['start', 'stop'])
        self.assertNotIn(9, worker._gateways)

    async def test_replacement_waits_for_old_connection_cleanup(self):
        await worker.start_gateway(9)
        self.data['token'] = 'replacement-only'
        await worker.restart_gateway(9)
        self.assertEqual(self.events, ['start', 'stop', 'start'])

    async def test_proxy_configuration_error_stops_existing_socket(self):
        await worker.start_gateway(9)
        self.loader.stop()
        with patch.object(worker, '_load_acc_presence', side_effect=ProxyConfigurationError()):
            with self.assertRaises(ProxyConfigurationError):
                await worker.reconcile_account_gateway(9)
        self.loader = patch.object(worker, '_load_acc_presence', return_value=None)
        self.loader.start()
        self.assertEqual(self.events, ['start', 'stop'])

    async def test_one_shot_timeout_is_cleaned(self):
        self.data.update(keep_online=0, reply_enabled=False)
        await worker.start_gateway(9)
        self.assertEqual(self.events, ['one_shot', 'stop'])
        self.assertNotIn(9, worker._gateways)

    async def test_identity_denial_prevents_new_gateway(self):
        dc._deny(self.data['token'], 401)
        with patch.object(worker, '_mark_gateway_auth_failed') as persist:
            await worker.start_gateway(9)
        persist.assert_called_once_with(9, 'version-1')
        self.mock_factory.assert_not_called()


class DatabaseFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        with SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                db.execute(table.delete())
            user = User(username='gateway-state-test', password_hash='test-only')
            db.add(user)
            db.flush()
            account = Account(owner_id=user.id, label='test', token_enc='version-1', token_valid=True)
            db.add(account)
            db.commit()
            self.account_id = account.id

    def test_matching_auth_failure_persists_invalid(self):
        worker._mark_gateway_auth_failed(self.account_id, 'version-1')
        with SessionLocal() as db:
            self.assertFalse(db.get(Account, self.account_id).token_valid)

    def test_old_connection_cannot_invalidate_replacement(self):
        with SessionLocal() as db:
            db.get(Account, self.account_id).token_enc = 'version-2'
            db.commit()
        worker._mark_gateway_auth_failed(self.account_id, 'version-1')
        with SessionLocal() as db:
            self.assertTrue(db.get(Account, self.account_id).token_valid)


if __name__ == '__main__':
    unittest.main()
