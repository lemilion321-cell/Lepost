import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
os.environ['TOKEN_ENC_SECRET'] = 'lepost-tests-only-token-secret'
from fastapi import HTTPException
from app.api import AccountIn, AccountPatch, add_account, patch_account, list_accounts, _enc_token, _dec_token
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

    def discord_fixture(self, discord_id='1234567890'):
        dc = MagicMock()
        dc.__aenter__ = AsyncMock(return_value=dc)
        dc.__aexit__ = AsyncMock(return_value=False)
        dc.me = AsyncMock(return_value={'id':discord_id, 'username':'fixture'})
        return dc

    async def test_same_account_is_rejected_even_with_a_different_label_or_token(self):
        with patch('app.api.Discord', return_value=self.discord_fixture()):
            await add_account(AccountIn(label='First', token='fictional-account-token'), self.user, self.db)
            for label, token in [('Second', 'fictional-account-token'), ('Renamed', 'fictional-new-token')]:
                with self.assertRaises(HTTPException) as error:
                    await add_account(AccountIn(label=label, token=token), self.user, self.db)
                self.assertEqual(error.exception.status_code, 409)
                self.db.rollback()
        self.assertEqual(self.db.query(Account).count(), 1)
        self.assertEqual(self.db.query(Account).one().label, 'First')

    async def test_token_update_cannot_duplicate_another_entry(self):
        first = Account(owner_id=self.user.id, label='First', token_enc=_enc_token('original-first'), dc_id='1234567890')
        second = Account(owner_id=self.user.id, label='Second', token_enc=_enc_token('original-second'), dc_id='9999999999')
        self.db.add_all([first, second]); self.db.commit()
        with patch('app.api.Discord', return_value=self.discord_fixture()):
            with self.assertRaises(HTTPException) as error:
                await patch_account(second.id, AccountPatch(token='fictional-account-token'), self.user, self.db)
        self.assertEqual(error.exception.status_code, 409)
        self.db.rollback()
        self.assertEqual(_dec_token(second.token_enc), 'original-second')
        self.assertEqual(self.db.query(Account).count(), 2)

    async def test_refreshing_own_token_remains_allowed(self):
        account = Account(owner_id=self.user.id, label='First', token_enc=_enc_token('original'), dc_id='1234567890')
        self.db.add(account); self.db.commit()
        with patch('app.api.Discord', return_value=self.discord_fixture()):
            await patch_account(account.id, AccountPatch(token='fictional-new-token'), self.user, self.db)
        self.assertEqual(_dec_token(account.token_enc), 'fictional-new-token')
        self.assertEqual(self.db.query(Account).count(), 1)

    async def test_legacy_entry_without_discord_id_is_protected(self):
        self.db.add(Account(owner_id=self.user.id, label='Legacy', token_enc=_enc_token('fictional-account-token'), dc_id=''))
        self.db.commit()
        with patch('app.api.Discord', return_value=self.discord_fixture()):
            with self.assertRaises(HTTPException) as error:
                await add_account(AccountIn(label='Duplicate', token='fictional-account-token'), self.user, self.db)
        self.assertEqual(error.exception.status_code, 409)
        self.db.rollback()
        self.assertEqual(self.db.query(Account).count(), 1)
