import os
import unittest
from unittest.mock import AsyncMock, MagicMock
from config import DISCORD_API

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'pr32-tests-only')
from app.discord_client import Discord, _denied_credentials


class RejectedCredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _denied_credentials.clear()

    def tearDown(self):
        _denied_credentials.clear()

    async def check_rejection(self, status):
        response = MagicMock(status=status, headers={'Content-Type':'application/json'}, url=DISCORD_API+'/users/@me')
        response.text = AsyncMock(return_value='{"message":"401: Unauthorized","code":0}')
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.request.return_value = context
        client = Discord('fictional-rejected-credential')
        client.session = session
        self.assertEqual((await client.me())['error'], status)
        self.assertEqual((await client.me())['error'], status)
        self.assertEqual(session.request.call_count, 1 if status == 401 else 2)
        self.assertEqual(response.text.await_count, 1 if status == 401 else 2)
        other = Discord('fictional-different-credential')
        other.session = MagicMock()
        other.session.request.return_value = context
        await other.me()
        other.session.request.assert_called_once()

    async def test_unauthorized_stops_repeat_requests(self):
        await self.check_rejection(401)

    async def test_forbidden_is_returned_without_global_credential_block(self):
        await self.check_rejection(403)
