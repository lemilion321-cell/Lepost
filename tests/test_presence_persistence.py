import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ['DB_URL']='sqlite://'
os.environ['JWT_SECRET']='presence-tests-only'
os.environ['TOKEN_ENC_SECRET']='presence-tests-only'
from fastapi import HTTPException
from app import api
from app.models import Account, Base, SessionLocal, User, engine, utcnow


class PresencePersistenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db=SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.user=User(username='presence-fixture',password_hash='test',is_admin=True)
        self.db.add(self.user);self.db.flush()
        self.account=Account(owner_id=self.user.id,label='Fixture',token_enc=api._enc_token('fictional-token'),
                             discord_status='idle',discord_custom_text='Before',discord_custom_emoji='🌞',keep_online=0)
        self.db.add(self.account);self.db.commit()
        self.request=api.PresenceIn(discord_status='dnd',discord_custom_text='After',discord_custom_emoji='😀',keep_online=1)

    def tearDown(self):
        self.db.close()

    def client(self, response=None, effect=None):
        client=MagicMock()
        client.__aenter__=AsyncMock(return_value=client)
        client.__aexit__=AsyncMock(return_value=False)
        client.set_custom_status=AsyncMock(return_value={} if response is None else response,side_effect=effect)
        return client

    def assert_original_status(self):
        self.db.refresh(self.account)
        self.assertEqual((self.account.discord_status,self.account.discord_custom_text,self.account.discord_custom_emoji,self.account.keep_online),('idle','Before','🌞',0))

    async def test_rejected_requests_preserve_settings_and_do_not_connect_or_retry(self):
        for code in (401,403,429,'NETWORK'):
            with self.subTest(code=code):
                dc=self.client({'error':code,'message':'Fixture rejection'})
                with patch('app.api.Discord',return_value=dc),patch('app.worker.restart_gateway',new=AsyncMock()) as restart,patch('app.worker.stop_gateway',new=AsyncMock()) as stop:
                    with self.assertRaises(HTTPException) as error:
                        await api.update_presence(self.account.id,self.request,self.user,self.db)
                    self.assertEqual(error.exception.status_code,400)
                    dc.set_custom_status.assert_awaited_once()
                    restart.assert_not_awaited();stop.assert_not_awaited()
                self.assert_original_status()
                if code==401:
                    self.assertIn('Perubahan belum disimpan',error.exception.detail)
                    self.assertNotIn('fictional-token',error.exception.detail)

    async def test_status_is_persisted_only_after_successful_discord_response(self):
        async def accepted(*args):
            self.assert_original_status()
            return {}
        dc=self.client(effect=accepted)
        with patch('app.api.Discord',return_value=dc),patch('app.worker.restart_gateway',new=AsyncMock()) as restart:
            result=await api.update_presence(self.account.id,self.request,self.user,self.db)
            self.assertTrue(result['ok'])
            dc.set_custom_status.assert_awaited_once_with('After','😀','dnd')
            restart.assert_awaited_once_with(self.account.id)
        self.db.refresh(self.account)
        self.assertEqual((self.account.discord_status,self.account.discord_custom_text,self.account.keep_online),('dnd','After',1))

    async def test_successful_offline_setting_stops_gateway(self):
        request=api.PresenceIn(discord_status='online',keep_online=0)
        with patch('app.api.Discord',return_value=self.client()),patch('app.worker.restart_gateway',new=AsyncMock()) as restart,patch('app.worker.stop_gateway',new=AsyncMock()) as stop:
            await api.update_presence(self.account.id,request,self.user,self.db)
            stop.assert_awaited_once_with(self.account.id);restart.assert_not_awaited()

    async def test_concurrent_token_replacement_does_not_apply_old_account_status(self):
        new_token=api._enc_token('fictional-replacement')
        async def replaced(*args):
            self.account.token_enc=new_token;self.db.commit();return {}
        with patch('app.api.Discord',return_value=self.client(effect=replaced)),patch('app.worker.restart_gateway',new=AsyncMock()) as restart:
            with self.assertRaises(HTTPException) as error:
                await api.update_presence(self.account.id,self.request,self.user,self.db)
            self.assertEqual(error.exception.status_code,409);restart.assert_not_awaited()
        self.assert_original_status()
        self.assertEqual(self.account.token_enc,new_token)

    async def test_concurrent_removal_is_not_undone_by_late_response(self):
        async def removed(*args):
            self.account.deleted_at=utcnow();self.account.token_enc='';self.db.commit();return {}
        with patch('app.api.Discord',return_value=self.client(effect=removed)),patch('app.worker.restart_gateway',new=AsyncMock()) as restart:
            with self.assertRaises(HTTPException) as error:
                await api.update_presence(self.account.id,self.request,self.user,self.db)
            self.assertEqual(error.exception.status_code,404);restart.assert_not_awaited()
        self.assert_original_status()
        self.assertIsNotNone(self.account.deleted_at)
        self.assertEqual(self.account.token_enc,'')
