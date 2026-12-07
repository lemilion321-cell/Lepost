import asyncio
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

import app.main  # Load all ORM tables.
from app.auth import hash_pw
from app.models import Base, User
from app.discord_oauth import start, callback, DiscordIdentity, DiscordLoginState, UserPlan
from app.api import admin_create_keys, redeem, admin_patch_user, login, KeyIn, LoginIn, RedeemIn, UserPatch


def request(path, state='', cookie=''):
    query = f'state={state}&code=example'.encode()
    return Request({'type':'http','method':'GET','scheme':'https','path':path,'query_string':query,'headers':[(b'cookie', f'lepost_oauth_state={cookie}'.encode())], 'server':('lepost.my.id',443)})

class Reply:
    def __init__(self, payload): self.payload = payload; self.status = 200
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def json(self): return self.payload

class FakeSession:
    def __init__(self, *args, **kwargs): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    def post(self, *args, **kwargs): return Reply({'access_token':'temporary'})
    def get(self, *args, **kwargs): return Reply({'id':'123456789', 'username':'test', 'global_name':'Test Discord', 'avatar':None})

class DiscordOAuthTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite:///:memory:')
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.env = patch.dict(os.environ, {'DISCORD_OAUTH_CLIENT_ID':'1234','DISCORD_OAUTH_CLIENT_SECRET':'test-secret','DISCORD_OAUTH_REDIRECT_URI':'https://lepost.my.id/api/auth/discord/callback'})
        self.env.start()
        self.network = patch('app.discord_oauth.aiohttp.ClientSession', FakeSession)
        self.network.start()
    def tearDown(self):
        self.network.stop(); self.env.stop(); self.db.close(); self.engine.dispose()
    def flow(self, uid=None):
        response = start(self.db, uid)
        url = json.loads(response.body)['url']
        nonce = parse_qs(urlparse(url).query)['state'][0]
        return nonce, request('/api/auth/discord/callback', nonce, nonce)
    def test_new_account_is_unprivileged_and_state_cannot_be_reused(self):
        nonce, req = self.flow()
        response = asyncio.run(callback(req, self.db))
        self.assertEqual(response.status_code, 303)
        identity = self.db.get(DiscordIdentity, '123456789')
        self.assertFalse(self.db.get(User, identity.user_id).is_admin)
        self.assertIsNone(self.db.get(DiscordLoginState, __import__('hashlib').sha256(nonce.encode()).hexdigest()))
        with self.assertRaises(HTTPException): asyncio.run(callback(req, self.db))
    def test_authorization_allows_first_time_consent(self):
        response = start(self.db)
        url = json.loads(response.body)['url']
        parameters = parse_qs(urlparse(url).query)
        self.assertEqual(parameters['scope'], ['identify'])
        self.assertNotIn('prompt', parameters)

    def test_admin_link_preserves_admin_and_retires_password_login(self):
        admin = User(username='existing_admin', password_hash=hash_pw('secret123'), is_admin=True)
        self.db.add(admin)
        self.db.commit()
        credentials = LoginIn(username=admin.username, password='secret123')
        login_request = Request({'type': 'http', 'headers': [], 'client': ('127.0.0.1', 1234)})
        self.assertTrue(login(login_request, credentials, self.db)['token'])

        _, link_request = self.flow(admin.id)
        asyncio.run(callback(link_request, self.db))
        _, login_request_oauth = self.flow()
        asyncio.run(callback(login_request_oauth, self.db))

        identity = self.db.get(DiscordIdentity, '123456789')
        self.assertEqual(identity.user_id, admin.id)
        self.assertTrue(self.db.get(User, identity.user_id).is_admin)
        self.assertEqual(self.db.query(User).count(), 1)
        with self.assertRaises(HTTPException) as error:
            login(login_request, credentials, self.db)
        self.assertEqual(error.exception.status_code, 410)

    def test_cookie_mismatch_rejected(self):
        nonce, _ = self.flow()
        with self.assertRaises(HTTPException): asyncio.run(callback(request('/api/auth/discord/callback', nonce, 'wrong'), self.db))
        self.assertEqual(self.db.query(User).count(), 0)
    def test_existing_customer_link_preserves_user(self):
        user = User(username='existing', password_hash=hash_pw('secret123'), is_admin=False, is_suspended=False)
        self.db.add(user); self.db.commit()
        _, req = self.flow(user.id)
        asyncio.run(callback(req, self.db))
        self.assertEqual(self.db.get(DiscordIdentity, '123456789').user_id, user.id)
        self.assertEqual(self.db.query(User).count(), 1)
    def test_identity_cannot_be_linked_to_another_account(self):
        first = User(username='first', password_hash=hash_pw('secret123'))
        second = User(username='second', password_hash=hash_pw('secret123'))
        self.db.add_all([first, second]); self.db.flush()
        self.db.add(DiscordIdentity(discord_id='123456789', user_id=first.id)); self.db.commit()
        _, req = self.flow(second.id)
        with self.assertRaises(HTTPException) as error: asyncio.run(callback(req, self.db))
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.db.get(DiscordIdentity, '123456789').user_id, first.id)

class PackageLabelTests(DiscordOAuthTests):
    def test_preset_key_redeem_and_admin_assignment(self):
        admin = User(username='owner', password_hash=hash_pw('secret123'), is_admin=True)
        customer = User(username='customer', password_hash=hash_pw('secret123'))
        self.db.add_all([admin, customer]); self.db.commit()
        key = admin_create_keys(KeyIn(plan_name='starter', days=7, max_accounts=10, max_queries=20), admin, self.db)[0]['key']
        redeem(RedeemIn(key=key), customer, self.db)
        self.assertEqual(self.db.get(UserPlan, customer.id).name, 'starter')
        patch = UserPatch(plan_name='pro', add_days=30, max_accounts=25, max_queries=75, allow_bypass=True, allow_proxy=True, allow_rpc=True, allow_auto_reply=False)
        admin_patch_user(customer.id, patch, admin, self.db)
        self.assertEqual(self.db.get(UserPlan, customer.id).name, 'pro')
    def test_label_cannot_claim_mismatched_limits(self):
        admin = User(username='owner', password_hash=hash_pw('secret123'), is_admin=True)
        self.db.add(admin); self.db.commit()
        with self.assertRaises(HTTPException):
            admin_create_keys(KeyIn(plan_name='starter', days=7, max_accounts=99, max_queries=20), admin, self.db)
