import os
import unittest
from unittest.mock import patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
from fastapi import HTTPException
from app.api import TokenCheckIn, check_token


class RetiredTokenCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_client_cannot_use_paste_check_to_contact_discord(self):
        for token in ('fictional-token-not-a-real-credential', ''):
            with self.subTest(empty=not token), patch('app.api.Discord') as discord:
                with self.assertRaises(HTTPException) as error:
                    await check_token(TokenCheckIn(token=token), user=None, db=None)
                self.assertEqual(error.exception.status_code, 410)
                self.assertIn('Simpan', error.exception.detail)
                discord.assert_not_called()
