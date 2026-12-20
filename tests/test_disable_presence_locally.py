import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'presence-off-tests-only')
os.environ.setdefault('TOKEN_ENC_SECRET', 'presence-off-tests-only')
from fastapi import HTTPException
from app import api
from app.models import Account, Base, Query, Log, SessionLocal, User, engine


class DisablePresenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.owner = User(username='owner', password_hash='fixture', is_admin=True)
        self.other = User(username='other', password_hash='fixture', is_admin=True)
        self.db.add_all([self.owner, self.other])
        self.db.flush()
        self.acc = Account(owner_id=self.owner.id, label='fixture', token_enc='unreadable-fixture',
                           keep_online=1, discord_status='idle', discord_custom_text='old', discord_custom_emoji='old')
        self.db.add(self.acc)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def client(self, result):
        client = MagicMock()
        client.__aenter__.return_value = client
        client.me = AsyncMock(return_value=result)
        client.set_custom_status = AsyncMock(return_value=result)
        return client

    async def test_disable_and_reset_without_decrypting_or_calling_discord(self):
        before = self.acc.token_enc
        with patch('app.api.Discord') as discord, patch('app.api._dec_token') as decrypt, patch(
                'app.worker.stop_gateway', new_callable=AsyncMock) as stop:
            result = await api.update_presence(self.acc.id, api.PresenceIn(), self.owner, self.db)
            discord.assert_not_called()
            decrypt.assert_not_called()
            stop.assert_awaited_once_with(self.acc.id)
        self.db.refresh(self.acc)
        self.assertFalse(result['applied_to_discord'])
        self.assertEqual((self.acc.keep_online, self.acc.discord_status, self.acc.discord_custom_text,
                          self.acc.discord_custom_emoji, self.acc.token_enc), (0, 'online', '', '', before))

    async def test_disable_saves_explicit_local_preferences(self):
        with patch('app.api.Discord') as discord, patch('app.worker.stop_gateway', new_callable=AsyncMock):
            await api.update_presence(self.acc.id, api.PresenceIn(keep_online=0, discord_status='invisible'), self.owner, self.db)
            discord.assert_not_called()
        self.db.refresh(self.acc)
        self.assertEqual(self.acc.discord_status, 'invisible')

    async def test_another_owner_cannot_disable_account(self):
        with patch('app.worker.stop_gateway', new_callable=AsyncMock) as stop:
            with self.assertRaises(HTTPException) as error:
                await api.update_presence(self.acc.id, api.PresenceIn(), self.other, self.db)
            stop.assert_not_awaited()
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.acc.keep_online, 1)

    async def test_local_token_replacement_preserves_preferences_and_stops_gateway(self):
        client = self.client({'id': '123456', 'username': 'fixture'})
        with patch('app.api.Discord', return_value=client), patch(
                'app.worker.stop_gateway', new_callable=AsyncMock) as stop, patch(
                'app.worker.restart_gateway', new_callable=AsyncMock) as restart:
            await api.patch_account(self.acc.id, api.AccountPatch(token='fictional-new-credential'), self.owner, self.db)
            stop.assert_awaited_once_with(self.acc.id, force=True)
            restart.assert_not_awaited()
        self.db.refresh(self.acc)
        self.assertEqual((self.acc.keep_online, self.acc.discord_status, self.acc.discord_custom_text,
                          self.acc.discord_custom_emoji), (1, 'idle', 'old', 'old'))
        client.set_custom_status.assert_not_awaited()

    async def test_pending_token_replacement_never_contacts_discord(self):
        before = self.acc.token_enc
        with patch('app.api.Discord') as discord, patch(
                'app.worker.stop_gateway', new_callable=AsyncMock) as stop:
            await api.patch_account(self.acc.id, api.AccountPatch(token='fictional-pending-credential'), self.owner, self.db)
            discord.assert_not_called()
            stop.assert_awaited_once_with(self.acc.id, force=True)
        self.db.refresh(self.acc)
        self.assertEqual((self.acc.token_enc, self.acc.keep_online, self.acc.discord_custom_text), (before, 1, 'old'))
        self.assertTrue(self.acc.token_quarantined)
        self.assertEqual(api._dec_token(self.acc.pending_token_enc), 'fictional-pending-credential')

    async def test_label_edit_does_not_change_presence(self):
        with patch('app.api.Discord') as discord, patch('app.worker.stop_gateway', new_callable=AsyncMock) as stop:
            await api.patch_account(self.acc.id, api.AccountPatch(label='renamed'), self.owner, self.db)
            stop.assert_not_awaited()
            discord.assert_not_called()
        self.assertEqual(self.acc.keep_online, 1)

    async def test_enable_still_requires_successful_discord_response(self):
        self.acc.token_enc = api._enc_token('fictional-credential')
        self.acc.keep_online = 0
        self.db.commit()
        with patch('app.api.Discord', return_value=self.client({'error': 401})), patch(
                'app.worker.restart_gateway', new_callable=AsyncMock) as restart:
            with self.assertRaises(HTTPException):
                await api.update_presence(self.acc.id, api.PresenceIn(keep_online=1), self.owner, self.db)
            restart.assert_not_awaited()
        self.db.refresh(self.acc)
        self.assertEqual(self.acc.keep_online, 0)


if __name__ == '__main__':
    unittest.main()
