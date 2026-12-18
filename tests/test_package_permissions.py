import os
import unittest
from datetime import timedelta
from unittest.mock import patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
os.environ['TOKEN_ENC_SECRET'] = 'lepost-tests-only-token-secret'

from fastapi import HTTPException
from app.api import UserPatch, QueryPatch, RpcIn, _require_feature, admin_patch_user, update_query, update_rpc
from app.auto_reply import AutoReplyInput, save_settings
from app.models import Account, Base, SessionLocal, User, UserLicense, engine, utcnow


class PackagePermissionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()
        self.user = User(username='package-user', password_hash='test')
        self.db.add(self.user)
        self.db.flush()
        self.account = Account(owner_id=self.user.id, label='test', token_enc='test')
        self.license = UserLicense(user_id=self.user.id, expires_at=utcnow() + timedelta(days=7),
                                   allow_proxy=False, allow_rpc=False, allow_auto_reply=False)
        self.db.add_all([self.account, self.license])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def test_denied_features_and_upgrade(self):
        with self.assertRaises(HTTPException) as denied:
            _require_feature(self.db, self.user, 'allow_proxy')
        self.assertEqual(denied.exception.status_code, 403)
        with self.assertRaises(HTTPException) as denied:
            await update_rpc(self.account.id, RpcIn(rpc_json='{}'), user=self.user, db=self.db)
        self.assertEqual(denied.exception.status_code, 403)
        with self.assertRaises(HTTPException) as denied:
            save_settings(self.account.id, AutoReplyInput(enabled=True, message='Halo'), user=self.user, db=self.db)
        self.assertEqual(denied.exception.status_code, 403)
        owner = User(username="owner", password_hash="test", is_admin=True)
        self.db.add(owner)
        self.db.commit()
        admin_patch_user(self.user.id, UserPatch(add_days=30, allow_proxy=True,
            allow_rpc=True, allow_auto_reply=True), owner, self.db)
        self.db.refresh(self.license)
        self.assertTrue(self.license.allow_proxy and self.license.allow_rpc and self.license.allow_auto_reply)
        _require_feature(self.db, self.user, 'allow_proxy')
        with patch('app.worker.restart_gateway') as restart:
            await update_rpc(self.account.id, RpcIn(rpc_json='{}'), user=self.user, db=self.db)
            restart.assert_awaited_once()
        self.assertTrue(save_settings(self.account.id, AutoReplyInput(enabled=True, message='Halo'), user=self.user, db=self.db)['ok'])

    def test_existing_bypass_requires_permission_on_restart_and_before_sending(self):
        import json
        from app.models import Query
        from app.worker import _posting_allowed

        second = Account(owner_id=self.user.id, label='second', token_enc='test')
        self.db.add(second)
        self.db.flush()
        query = Query(query_type="bypass", channel_id="123456", status="active",
                      bypass_data=json.dumps([{"account_id": self.account.id}, {"account_id": second.id}]))
        self.license.allow_bypass = True
        self.db.add(query)
        self.db.commit()
        self.assertTrue(_posting_allowed(query.id))
        self.license.allow_bypass = False
        self.db.commit()
        self.assertFalse(_posting_allowed(query.id))
        query.status = "stopped"
        self.db.commit()
        with self.assertRaises(HTTPException) as denied:
            update_query(query.id, QueryPatch(status="active"), self.user, self.db)
        self.assertEqual(denied.exception.status_code, 403)
        self.assertEqual(query.status, "stopped")


    async def test_rpc_revocation_filters_presence_and_updates_live_gateway(self):
        import json
        from unittest.mock import AsyncMock, patch
        from app import worker

        self.license.allow_rpc = True
        self.account.rpc_json = json.dumps({'enabled': True, 'name': 'Example', 'type': 0})
        self.db.commit()
        with patch.object(worker, 'SessionLocal', return_value=self.db), patch.object(worker, '_dec_token', return_value='test'), patch.object(self.db, 'close'):
            self.assertTrue(worker._build_activities(worker._load_acc_presence(self.account.id)['rpc_json']))
            self.license.allow_rpc = False
            self.db.commit()
            self.assertEqual(worker._build_activities(worker._load_acc_presence(self.account.id)['rpc_json']), [])
            self.license.allow_rpc = True
            self.license.expires_at = utcnow() - timedelta(seconds=1)
            self.db.commit()
            self.assertEqual(worker._build_activities(worker._load_acc_presence(self.account.id)['rpc_json']), [])
            self.user.is_admin = True
            self.db.commit()
            self.assertTrue(worker._build_activities(worker._load_acc_presence(self.account.id)['rpc_json']))
            self.user.is_suspended = True
            self.db.commit()
            self.assertEqual(worker._build_activities(worker._load_acc_presence(self.account.id)['rpc_json']), [])

        gateway = type('Gateway', (), {})()
        gateway.proxy = ''
        gateway.activities = [{'type': 0, 'name': 'Example'}]
        gateway._credential_signature = ('test', '')
        gateway._configuration_signature = None
        gateway.update_presence = lambda status, text, emoji, acts: setattr(gateway, 'activities', acts)
        gateway.send_presence = AsyncMock()
        with patch.object(worker, '_gateways', {self.account.id: gateway}), \
             patch.object(worker, '_load_acc_presence', return_value={
                 'rpc_json': '{}', 'proxy': '', 'token': 'test', 'keep_online': 1,
                 'reply_enabled': False, 'status': 'online', 'custom_text': '',
                 'custom_emoji': '', 'credential_version': 'test'}), \
             patch.object(worker.asyncio, 'sleep', side_effect=__import__('asyncio').CancelledError):
            with self.assertRaises(__import__('asyncio').CancelledError):
                await worker.sync_gateway_rpc_permissions()
        self.assertEqual(gateway.activities, [])
        gateway.send_presence.assert_awaited_once()

    async def test_proxy_entitlement_changes_effective_connection(self):
        from unittest.mock import patch
        from app.models import effective_account_proxy
        from app import worker

        self.account.proxy = 'socks5://proxy.example:1080'
        self.license.allow_proxy = True
        self.db.commit()
        self.assertEqual(effective_account_proxy(self.db, self.account), self.account.proxy)
        with patch.object(worker, 'SessionLocal', return_value=self.db), patch.object(worker, '_dec_token', return_value='test'), patch.object(self.db, 'close'):
            self.assertEqual(worker._load_acc(self.account.id)['proxy'], self.account.proxy)
            self.assertEqual(worker._load_acc_presence(self.account.id)['proxy'], self.account.proxy)
            self.license.allow_proxy = False
            self.db.commit()
            from app.models import ProxyConfigurationError
            with self.assertRaises(ProxyConfigurationError):
                worker._load_acc(self.account.id)
            with self.assertRaises(ProxyConfigurationError):
                worker._load_acc_presence(self.account.id)
            self.assertEqual(self.account.proxy, 'socks5://proxy.example:1080')
            self.license.allow_proxy = True
            self.db.commit()
            self.assertEqual(worker._load_acc(self.account.id)['proxy'], self.account.proxy)

    async def test_live_gateway_stops_when_proxy_permission_disappears(self):
        import asyncio
        from unittest.mock import AsyncMock
        from app import worker
        from app.models import ProxyConfigurationError

        gateway = type('Gateway', (), {})()
        gateway.proxy = 'socks5://proxy.example:1080'
        gateway.activities = []
        gateway.send_presence = AsyncMock()
        gateway.stop = AsyncMock()
        with patch.object(worker, '_gateways', {self.account.id: gateway}), \
             patch.object(worker, '_load_acc_presence', side_effect=ProxyConfigurationError()), \
             patch.object(worker, 'restart_gateway', new_callable=AsyncMock) as restart, \
             patch.object(worker.asyncio, 'sleep', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await worker.sync_gateway_rpc_permissions()
        restart.assert_not_awaited()
        gateway.stop.assert_awaited_once()
        gateway.send_presence.assert_not_awaited()
