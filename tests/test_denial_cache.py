import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'denial-cache-tests-only')
from config import DISCORD_API
from aiohttp import WSServerHandshakeError
from app.discord_client import Discord, GatewayClient, _denial_status, _deny, _denied_credentials, _gateway_terminal


class DenialCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _denied_credentials.clear()
        _gateway_terminal.clear()
        self.clock_patch = patch('app.discord_client.monotonic', return_value=100.0)
        self.clock = self.clock_patch.start()
        self.response = MagicMock(status=401, headers={'Content-Type':'application/json'}, url=DISCORD_API+'/users/@me')
        self.response.text = AsyncMock(return_value='{"id":"fixture","message":"401: Unauthorized","code":0}')
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=self.response)
        context.__aexit__ = AsyncMock(return_value=False)
        self.client = Discord('fictional-cache-fixture')
        self.client.session = MagicMock()
        self.client.session.request.return_value = context

    def tearDown(self):
        self.clock_patch.stop()
        _denied_credentials.clear()
        _gateway_terminal.clear()

    async def test_401_suppresses_requests_until_exactly_sixty_seconds(self):
        self.assertEqual((await self.client.me())['error'], 401)
        self.clock.return_value = 159.999
        self.assertEqual((await self.client.me())['error'], 401)
        self.client.session.request.assert_called_once()
        self.clock.return_value = 160.0
        self.response.status = 200
        self.assertEqual((await self.client.me())['id'], 'fixture')
        self.assertEqual(self.client.session.request.call_count, 2)
        self.assertIsNone(_denial_status(self.client.token))
        self.assertEqual(_denied_credentials, {})

    async def test_403_does_not_block_other_endpoints(self):
        self.response.status = 403
        self.assertEqual((await self.client._req('GET', '/fixture/forbidden'))['error'], 403)
        self.assertEqual(_denied_credentials, {})
        self.response.status = 200
        self.assertEqual((await self.client.me())['id'], 'fixture')
        self.assertEqual(self.client.session.request.call_count, 2)

    async def test_reading_cache_does_not_extend_expiry(self):
        _deny(self.client.token, 401)
        for timestamp in (110, 130, 159):
            self.clock.return_value = timestamp
            self.assertEqual(_denial_status(self.client.token), 401)
        self.clock.return_value = 160
        self.assertIsNone(_denial_status(self.client.token))

    async def test_expiry_does_not_mark_credentials_valid_or_issue_request(self):
        _deny(self.client.token, 401)
        self.clock.return_value = 160
        self.assertIsNone(_denial_status(self.client.token))
        self.client.session.request.assert_not_called()
        self.response.status = 401
        self.assertEqual((await self.client.me())['error'], 401)
        self.clock.return_value = 219.999
        self.assertEqual(_denial_status(self.client.token), 401)
        self.clock.return_value = 220
        self.assertIsNone(_denial_status(self.client.token))

    async def test_credentials_are_isolated_and_raw_token_is_not_cache_key(self):
        _deny(self.client.token, 401)
        self.assertIsNone(_denial_status('fictional-other-fixture'))
        self.assertNotIn(self.client.token, _denied_credentials)

    async def test_403_cannot_create_or_extend_global_denial(self):
        _deny(self.client.token, 403)
        self.assertIsNone(_denial_status(self.client.token))
        _deny(self.client.token, 401)
        self.clock.return_value = 150
        _deny(self.client.token, 403)
        self.clock.return_value = 160
        self.assertIsNone(_denial_status(self.client.token))

    async def test_gateway_403_stops_connection_without_global_token_denial(self):
        gateway = GatewayClient(self.client.token)
        gateway._running = True
        gateway._connect = AsyncMock(side_effect=WSServerHandshakeError(
            request_info=MagicMock(), history=(), status=403, message='fixture forbidden'))
        await gateway._run()
        gateway._connect.assert_awaited_once()
        self.assertFalse(gateway._running)
        self.assertIsNone(_denial_status(self.client.token))

    async def test_gateway_401_stops_without_global_identity_denial(self):
        gateway = GatewayClient(self.client.token)
        gateway._running = True
        gateway._connect = AsyncMock(side_effect=WSServerHandshakeError(
            request_info=MagicMock(), history=(), status=401, message='fixture unauthorized'))
        await gateway._run()
        self.assertIsNone(_denial_status(self.client.token))
        self.assertEqual(gateway.terminal_code, 401)
        self.assertFalse(gateway._running)
        gateway._connect.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
