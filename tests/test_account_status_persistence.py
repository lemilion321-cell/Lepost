"""Stored observations survive a new session/process; requests are all mocked."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import api, worker
from app.account_status import record_auth_observation
from app.models import Account, Base, User, utcnow


class PersistedStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.url = 'sqlite:///' + str(Path(self.directory.name) / 'fixture.sqlite')
        self.engine = create_engine(self.url)
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.db = self.sessions()
        self.user = User(username='status-fixture', password_hash='fictional', is_admin=True)
        self.db.add(self.user)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.directory.cleanup()

    def account(self, valid=None):
        account = Account(owner_id=self.user.id, label='Saved fixture',
                          token_enc=api._enc_token('fictional-saved-token'), token_valid=valid,
                          token_checked_at=utcnow() - timedelta(days=2), keep_online=0)
        self.db.add(account)
        self.db.commit()
        return account

    def client(self, method, result):
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        setattr(client, method, AsyncMock(return_value=result))
        return client

    def read_in_new_process(self, account_id):
        script = '''
import json
from app import api
from app.models import User, SessionLocal
with SessionLocal() as db:
    user = db.query(User).filter_by(username='status-fixture').one()
    rows = api.list_accounts(user, db)
    print(json.dumps([{key: row[key] for key in ('id','token_valid','token_checked_at')} for row in rows]))
'''
        env = dict(os.environ, DB_URL=self.url)
        result = subprocess.run([sys.executable, '-c', script], env=env, text=True,
                                capture_output=True, check=True, timeout=20)
        return next(row for row in json.loads(result.stdout) if row['id'] == account_id)

    async def test_add_and_replacement_remain_valid_in_a_new_process(self):
        with patch.object(api, '_account_identity', new_callable=AsyncMock,
                          return_value={'id': '12345', 'username': 'fixture'}) as identity:
            saved = await api.add_account(api.AccountIn(label='Fixture', token='fictional-add'), self.user, self.db)
            identity.assert_awaited_once()
            first = self.read_in_new_process(saved['id'])
            self.assertIs(first['token_valid'], True)
            self.assertIsNotNone(first['token_checked_at'])
            identity.reset_mock()
            await api.patch_account(saved['id'], api.AccountPatch(token='fictional-replacement'), self.user, self.db)
            identity.assert_awaited_once()
            updated = self.read_in_new_process(saved['id'])
            self.assertIs(updated['token_valid'], True)
            self.assertGreaterEqual(updated['token_checked_at'], first['token_checked_at'])

    async def test_successful_guild_and_channel_requests_persist_without_a_probe(self):
        account = self.account()
        encrypted = account.token_enc
        for operation, method, args in [
            (api.fetch_guilds, 'get_guilds', (account.id,)),
            (api.fetch_channels, 'get_channels', (account.id, '12345')),
        ]:
            account.token_valid = None
            self.db.commit()
            client = self.client(method, [])
            with patch.object(api, 'Discord', return_value=client):
                self.assertEqual(await operation(*args, self.user, self.db), [])
            getattr(client, method).assert_awaited_once()
            client.me.assert_not_called()
            self.assertIs(self.read_in_new_process(account.id)['token_valid'], True)
            self.db.refresh(account)
            self.assertEqual(account.token_enc, encrypted)
            self.assertEqual(account.label, 'Saved fixture')

    async def test_successful_existing_send_persists_without_an_extra_request(self):
        account = self.account()
        snapshot = {'id': account.id, 'credential_version': account.token_enc,
                    'token': 'fictional-saved-token', 'proxy': '', 'label': account.label, 'user': 'fixture'}
        client = self.client('send', {'id': 'fictional-message-id'})
        cfg = {'id': 1, 'type': 'auto', 'targets': [{'account_id': account.id}],
               'content': 'Unchanged fixture message', 'embed': {}, 'channel_id': '12345',
               'channel_name': 'fixture', 'webhook': ''}
        with patch.object(worker, 'SessionLocal', self.sessions), patch.object(worker, 'Discord', return_value=client), \
             patch.object(worker, '_load_acc', return_value=snapshot), \
             patch.object(worker, '_channel_slowmode', new_callable=AsyncMock, return_value=0), \
             patch.object(worker, '_account_channel_cooldown_remaining', return_value=0), \
             patch.object(worker, '_claim_account_channel', return_value=True), patch.object(worker, '_log'):
            self.assertTrue(await worker._post_once(cfg, 0))
        client.send.assert_awaited_once()
        client.me.assert_not_called()
        self.assertIs(self.read_in_new_process(account.id)['token_valid'], True)

    async def test_late_success_cannot_overwrite_newer_rejection_or_replacement(self):
        account = self.account(False)
        started = account.token_checked_at - timedelta(seconds=1)
        self.assertFalse(record_auth_observation(self.db, account.id, account.token_enc, [], started, authenticated=True))
        old_cipher = account.token_enc
        account.token_enc = api._enc_token('fictional-new-credential')
        self.db.commit()
        self.assertFalse(record_auth_observation(self.db, account.id, old_cipher, [], utcnow(), authenticated=True))
        self.db.refresh(account)
        self.assertIs(account.token_valid, False)

    async def test_unknown_errors_and_empty_payload_cannot_be_recorded_as_success(self):
        account = self.account(None)
        for result in [{}, {'error': 'NETWORK'}, {'error': 403}, {'error': 'BLOCKED_BY_CLOUDFLARE'}]:
            self.assertFalse(record_auth_observation(self.db, account.id, account.token_enc,
                                                    result, utcnow(), authenticated=True))
        self.db.refresh(account)
        self.assertIsNone(account.token_valid)


if __name__ == '__main__':
    unittest.main()
