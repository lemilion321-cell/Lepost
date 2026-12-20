"""Pending credentials never become active or generate external API requests."""
import asyncio
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'local-quarantine-tests-only'
os.environ['TOKEN_ENC_SECRET'] = 'local-quarantine-tests-only'

from fastapi import HTTPException
from sqlalchemy import create_engine, text, inspect
from app import api, worker, models
from app.auto_reply import AutoReplySetting, AutoReplyInput, save_settings, get_settings
from app.main import backfill_account_profiles
from app.models import Account, Base, Log, Query, SessionLocal, User, engine, utcnow


class LocalCredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.owner = User(username='local-owner', password_hash='fixture', is_admin=True)
        self.other = User(username='local-other', password_hash='fixture', is_admin=True)
        self.db.add_all([self.owner, self.other]); self.db.flush()
        self.account = Account(owner_id=self.owner.id, label='Existing',
            token_enc=api._enc_token('OLD_FICTIONAL_CREDENTIAL'), token_valid=True,
            token_checked_at=utcnow()-timedelta(minutes=20), dc_id='123456',
            discord_username='existing', discord_status='idle', discord_custom_text='saved status',
            discord_custom_emoji='fixture', keep_online=1)
        self.unrelated = Account(owner_id=self.other.id, label='Other',
            token_enc=api._enc_token('OTHER_FICTIONAL_CREDENTIAL'), token_valid=True,
            dc_id='234567', keep_online=0)
        self.db.add_all([self.account, self.unrelated]); self.db.flush()
        self.query = Query(channel_id='123456', query_type='auto', status='active',
            content='KEEP THIS MESSAGE', bypass_data=json.dumps([{'account_id': self.account.id}]),
            last_run=utcnow()-timedelta(minutes=1))
        self.db.add(self.query); self.db.flush()
        self.db.add(Log(query_id=self.query.id, level='INFO', message='KEEP THIS LOG'))
        self.db.commit()
        self.original = (self.account.token_enc, self.query.last_run, self.query.bypass_data,
                         self.query.content, self.query.status, self.unrelated.token_enc)
        self.no_http = patch('aiohttp.ClientSession', side_effect=AssertionError('Unexpected HTTP client'))
        self.http = self.no_http.start()
        self.no_gateway = patch('app.auto_reply.ReplyGateway', side_effect=AssertionError('Unexpected Gateway'))
        self.gateway = self.no_gateway.start()

    def tearDown(self):
        self.no_http.stop(); self.no_gateway.stop()
        self.db.close()

    def assert_no_network(self):
        self.http.assert_not_called(); self.gateway.assert_not_called()

    async def quarantine(self):
        return await api.patch_account(self.account.id,
            api.AccountPatch(token='NEW_FICTIONAL_CREDENTIAL'), self.owner, self.db)

    async def test_paste_compatibility_endpoint_never_validates(self):
        for _ in range(3):
            result = await api.check_token(api.TokenCheckIn(token='NEW_FICTIONAL_CREDENTIAL'), self.owner, self.db)
            self.assertIsNone(result['valid'])
        self.assert_no_network()

    async def test_add_saves_pending_ciphertext_and_returns_unknown(self):
        result = await api.add_account(api.AccountIn(label='New local',token='NEW_FICTIONAL_CREDENTIAL'), self.owner, self.db)
        account = self.db.get(Account,result['id'])
        self.assertEqual(result['credential_state'],'stored_locally')
        self.assertEqual(account.token_enc,'')
        self.assertNotIn('NEW_FICTIONAL_CREDENTIAL',account.pending_token_enc)
        self.assertEqual(api._dec_token(account.pending_token_enc),'NEW_FICTIONAL_CREDENTIAL')
        self.assertTrue(account.token_quarantined)
        self.assertIsNone(account.token_valid); self.assertIsNone(account.token_checked_at)
        self.assertIsNone(worker._load_acc(account.id)); self.assertIsNone(worker._load_acc_presence(account.id))
        public = json.dumps(api.list_accounts(self.owner,self.db))
        for secret in ['NEW_FICTIONAL_CREDENTIAL',account.pending_token_enc,'pending_token_enc']:
            self.assertNotIn(secret,public)
        self.assert_no_network()

    async def test_replace_preserves_old_cipher_and_drafts_and_closes_existing_socket(self):
        self.db.add(AutoReplySetting(account_id=self.account.id,enabled=True,message='KEEP REPLY'))
        self.db.commit()
        socket = MagicMock(); socket.stop = AsyncMock()
        worker._gateways[self.account.id]=socket
        try:
            await self.quarantine()
            socket.stop.assert_awaited_once()
            self.assertNotIn(self.account.id,worker._gateways)
        finally:
            worker._gateways.pop(self.account.id,None)
        self.db.expire_all()
        self.assertEqual((self.account.token_enc,self.query.last_run,self.query.bypass_data,
            self.query.content,self.query.status,self.unrelated.token_enc),self.original)
        self.assertEqual((self.account.keep_online,self.account.discord_status,
            self.account.discord_custom_text,self.account.discord_custom_emoji),
            (1,'idle','saved status','fixture'))
        self.assertTrue(self.account.token_quarantined)
        self.assertEqual(api._dec_token(self.account.pending_token_enc),'NEW_FICTIONAL_CREDENTIAL')
        public = next(item for item in api.list_accounts(self.owner,self.db) if item['id']==self.account.id)
        self.assertEqual(public['keep_online'],0)
        self.assertFalse(get_settings(self.account.id,self.owner,self.db)['enabled'])
        self.assertTrue(self.db.get(AutoReplySetting,self.account.id).enabled)
        self.assertEqual(self.db.query(Log).count(),1)
        self.assert_no_network()

    async def test_pending_account_cannot_be_used_by_read_write_or_validation_routes(self):
        await self.quarantine()
        operations = [
            lambda: api.validate_account(self.account.id,self.owner,self.db),
            lambda: api.fetch_guilds(self.account.id,self.owner,self.db),
            lambda: api.fetch_channels(self.account.id,'123456',self.owner,self.db),
            lambda: api.sync_account_profile(self.account.id,self.owner,self.db),
            lambda: api.update_presence(self.account.id,api.PresenceIn(keep_online=1),self.owner,self.db),
            lambda: api.update_rpc(self.account.id,api.RpcIn(),self.owner,self.db),
        ]
        for operation in operations:
            with self.assertRaises(HTTPException) as caught:
                await operation()
            self.assertEqual(caught.exception.status_code,409)
        with self.assertRaises(HTTPException) as caught:
            save_settings(self.account.id,AutoReplyInput(enabled=True,message='fixture'),self.owner,self.db)
        self.assertEqual(caught.exception.status_code,409)
        self.assert_no_network()

    async def test_worker_and_startup_never_promote_or_use_pending_token(self):
        await self.quarantine()
        self.assertIsNone(worker._load_acc(self.account.id))
        self.assertIsNone(worker._load_acc_presence(self.account.id))
        self.assertIsNone(worker._load_cfg(self.query.id))
        self.assertFalse(worker._posting_allowed(self.query.id))
        await worker.run_query_loop(self.query.id)
        await worker.reconcile_account_gateway(self.account.id,one_shot=True)
        await worker.start_all_gateways()
        await backfill_account_profiles()
        self.db.expire_all()
        self.assertEqual(self.query.content,'KEEP THIS MESSAGE')
        self.assertEqual(self.query.status,'active')
        self.assert_no_network()

    async def test_late_gateway_and_rest_failures_cannot_overwrite_pending_state(self):
        old = worker._load_acc(self.account.id)
        await self.quarantine()
        worker._mark_gateway_auth_failed(self.account.id,old['credential_version'])
        worker._record_credential_rejection(old,{'error':401,'source':'upstream','auth_failure':True},utcnow())
        self.db.refresh(self.account)
        self.assertIsNone(self.account.token_valid)
        self.assertIsNone(self.account.token_checked_at)
        self.assertTrue(self.account.token_quarantined)
        self.assert_no_network()

    async def test_manual_check_that_started_before_quarantine_cannot_mark_pending_valid(self):
        async def late_response():
            self.account.pending_token_enc=api._enc_token('NEW_FICTIONAL_CREDENTIAL')
            self.account.token_quarantined=True
            self.account.token_valid=None; self.account.token_checked_at=None
            self.db.commit()
            return {'id':'123456','username':'stale'}
        client=MagicMock();client.__aenter__=AsyncMock(return_value=client)
        client.__aexit__=AsyncMock(return_value=False);client.me=AsyncMock(side_effect=late_response)
        with patch.object(api,'Discord',return_value=client):
            result=await api.validate_account(self.account.id,self.owner,self.db)
        self.db.refresh(self.account)
        self.assertIsNone(result['token_valid']);self.assertIsNone(self.account.token_valid)
        self.assertEqual(self.account.discord_username,'existing')
        self.assert_no_network()

    async def test_other_owner_cannot_replace_or_read_pending(self):
        with self.assertRaises(HTTPException) as caught:
            await api.patch_account(self.account.id,api.AccountPatch(token='foreign-fixture'),self.other,self.db)
        self.assertEqual(caught.exception.status_code,404)
        self.assertFalse(self.account.token_quarantined)
        self.assert_no_network()

    async def test_delete_removes_pending_credential_but_preserves_drafts(self):
        await self.quarantine()
        await api.del_account(self.account.id,user=self.owner,db=self.db)
        self.db.refresh(self.account)
        self.assertEqual(self.account.pending_token_enc,'')
        self.assertEqual(self.db.query(Query).count(),1)
        self.assertEqual(self.db.query(Log).count(),1)
        self.assertEqual(self.query.content,'KEEP THIS MESSAGE')
        self.assert_no_network()

    async def test_disabling_presence_remains_local_and_available(self):
        await self.quarantine()
        result=await api.update_presence(self.account.id,api.PresenceIn(keep_online=0),self.owner,self.db)
        self.assertFalse(result['applied_to_discord'])
        self.assertEqual(self.account.keep_online,0)
        self.assert_no_network()

    async def test_label_or_extra_input_cannot_promote_pending_credentials(self):
        await self.quarantine()
        pending=self.account.pending_token_enc
        data=api.AccountPatch(label='Renamed',token_quarantined=False,pending_token_enc='do-not-accept')
        await api.patch_account(self.account.id,data,self.owner,self.db)
        self.db.refresh(self.account)
        self.assertTrue(self.account.token_quarantined)
        self.assertEqual(self.account.pending_token_enc,pending)
        self.assertEqual(self.account.token_enc,self.original[0])
        self.assert_no_network()

    async def test_empty_input_is_rejected_without_storage_changes(self):
        count=self.db.query(Account).count()
        for operation in [
            lambda: api.check_token(api.TokenCheckIn(token=' '*30),self.owner,self.db),
            lambda: api.add_account(api.AccountIn(label='empty',token=' '*30),self.owner,self.db),
            lambda: api.patch_account(self.account.id,api.AccountPatch(token=' '*30),self.owner,self.db),
        ]:
            with self.assertRaises(HTTPException) as caught:
                await operation()
            self.assertEqual(caught.exception.status_code,400)
        self.assertEqual(self.db.query(Account).count(),count)
        self.assertEqual(self.account.token_enc,self.original[0])
        self.assertFalse(self.account.token_quarantined)
        self.assert_no_network()

    async def test_archived_pending_account_does_not_block_remaining_active_targets(self):
        await self.quarantine()
        await api.del_account(self.account.id,user=self.owner,db=self.db)
        accounts=[Account(owner_id=self.owner.id,label='legacy-'+str(i),
            token_enc=api._enc_token('FICTIONAL_LEGACY_'+str(i)),dc_id=str(345678+i)) for i in range(2)]
        self.db.add_all(accounts);self.db.flush()
        self.query.query_type='bypass';self.query.status='active'
        self.query.bypass_data=json.dumps([{'account_id':a.id} for a in [self.account]+accounts])
        self.db.commit()
        config=worker._load_cfg(self.query.id)
        self.assertEqual([t['account_id'] for t in config['targets']],[a.id for a in accounts])
        self.assertTrue(worker._posting_allowed(self.query.id))
        self.assert_no_network()


class QuarantineMigrationTests(unittest.TestCase):
    def test_additive_migration_is_idempotent_and_preserves_existing_values(self):
        legacy=create_engine('sqlite://')
        with legacy.begin() as conn:
            conn.execute(text('CREATE TABLE accounts (id INTEGER PRIMARY KEY, token_enc TEXT NOT NULL, label TEXT NOT NULL, keep_online INTEGER NOT NULL)'))
            conn.execute(text("INSERT INTO accounts VALUES (9, 'KEEP_CIPHERTEXT', 'KEEP_LABEL', 1)"))
        with patch.object(models,'engine',legacy):
            models._migrate();models._migrate()
        with legacy.connect() as conn:
            row=conn.execute(text('SELECT id,token_enc,label,keep_online,pending_token_enc,token_quarantined FROM accounts')).one()
        self.assertEqual(tuple(row),(9,'KEEP_CIPHERTEXT','KEEP_LABEL',1,'',False))
        self.assertIn('pending_token_enc',{c['name'] for c in inspect(legacy).get_columns('accounts')})
        legacy.dispose()

    def test_new_columns_have_postgresql_compatible_defaults(self):
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.schema import CreateColumn
        pending=str(CreateColumn(Account.__table__.c.pending_token_enc).compile(dialect=postgresql.dialect()))
        quarantine=str(CreateColumn(Account.__table__.c.token_quarantined).compile(dialect=postgresql.dialect()))
        self.assertIn("DEFAULT ''",pending)
        self.assertIn('DEFAULT FALSE',quarantine)
        self.assertIn('NOT NULL',pending)
        self.assertIn('NOT NULL',quarantine)
