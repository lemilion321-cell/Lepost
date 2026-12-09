import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
os.environ['TOKEN_ENC_SECRET'] = 'lepost-tests-only-token-secret'
from fastapi import HTTPException
from app.api import AccountIn, add_account, list_accounts
from app.models import Base, engine, SessionLocal, User, UserLicense, Account, Query, utcnow


class AccountLinkingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.user = User(username='buyer', password_hash='fixture')
        self.db.add(self.user); self.db.flush()
        self.license = UserLicense(user_id=self.user.id, max_accounts=5, expires_at=utcnow()+timedelta(days=7))
        self.db.add(self.license); self.db.commit()

    def tearDown(self):
        self.db.close()

    async def test_linking_checks_identity_once_and_stays_inactive(self):
        class FakeDiscord:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        dc = FakeDiscord()
        dc.me = AsyncMock(return_value={'id':'1234567890','username':'fixture'})
        dc.send = AsyncMock()
        with patch('app.api.Discord', return_value=dc), patch('app.worker.GatewayClient') as gateway:
            await add_account(AccountIn(label='Test', token='fictional-account-token'), self.user, self.db)
        dc.me.assert_awaited_once()
        dc.send.assert_not_awaited()
        gateway.assert_not_called()
        account = self.db.query(Account).one()
        self.assertEqual(account.keep_online, 0)
        self.assertEqual(self.db.query(Query).count(), 0)
        result = list_accounts(self.user, self.db)[0]
        self.assertTrue(result['token_valid'])
        self.assertIsNotNone(result['token_checked_at'])

    async def test_expired_plan_does_not_contact_discord(self):
        self.license.expires_at = utcnow()-timedelta(days=1)
        self.db.commit()
        with patch('app.api.Discord') as client:
            with self.assertRaises(HTTPException) as error:
                await add_account(AccountIn(label='Test', token='fictional-account-token'), self.user, self.db)
        self.assertEqual(error.exception.status_code, 403)
        client.assert_not_called()
