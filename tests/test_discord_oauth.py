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
        for secret in ('test-secret', ''):
            with patch.dict(os.environ, {'DISCORD_OAUTH_CLIENT_SECRET': secret}):
                with self.assertRaises(HTTPException) as denied:
                    login(login_request, credentials, self.db)
                self.assertEqual(denied.exception.status_code, 410)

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
    def test_legacy_license_survives_discord_link_and_fresh_login(self):
        from datetime import timedelta
        from app.models import UserLicense, utcnow
        from app.api import me
        user = User(username='legacy_paid', password_hash=hash_pw('secret123'))
        self.db.add(user); self.db.flush()
        expiry = utcnow() + timedelta(days=12)
        license_row = UserLicense(user_id=user.id, expires_at=expiry, max_accounts=25, max_queries=75,
            allow_bypass=True, allow_proxy=True, allow_rpc=True, allow_auto_reply=False)
        self.db.add(license_row); self.db.commit()
        original_id, license_id = user.id, license_row.id
        _, req = self.flow(original_id)
        asyncio.run(callback(req, self.db))
        self.db.close()
        self.db = sessionmaker(bind=self.engine)()
        _, req = self.flow()
        asyncio.run(callback(req, self.db))
        identity = self.db.get(DiscordIdentity, '123456789')
        self.assertEqual(identity.user_id, original_id)
        profile = me(self.db.get(User, original_id), self.db)
        self.assertTrue(profile['has_license'])
        self.assertFalse(profile['expired'])
        self.assertEqual(profile['max_accounts'], 25)
        self.assertEqual(profile['max_queries'], 75)
        self.assertTrue(profile['allow_bypass'])
        persisted = self.db.query(UserLicense).filter_by(user_id=original_id).one()
        self.assertEqual(persisted.id, license_id)
        self.assertEqual(persisted.expires_at, expiry)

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
        with self.assertRaises(HTTPException) as denied:
            admin_create_keys(KeyIn(plan_name='starter'), admin, self.db)
        self.assertEqual(denied.exception.status_code, 410)
        patch = UserPatch(plan_name='pro', add_days=30, max_accounts=25, max_queries=75, allow_bypass=True, allow_proxy=True, allow_rpc=True, allow_auto_reply=False)
        admin_patch_user(customer.id, patch, admin, self.db)
        self.assertEqual(self.db.get(UserPlan, customer.id).name, 'pro')
    def test_package_survives_fresh_discord_sessions(self):
        from app.api import me
        from app.discord_oauth import complete
        from app.auth import serializer
        _, req = self.flow()
        asyncio.run(callback(req, self.db))
        identity = self.db.get(DiscordIdentity, '123456789')
        customer_id = identity.user_id
        owner = User(username='owner_session_test', password_hash=hash_pw('secret123'), is_admin=True)
        self.db.add(owner)
        self.db.commit()
        admin_patch_user(customer_id, UserPatch(plan_name='starter', add_days=7,
            max_accounts=10, max_queries=20), owner, self.db)
        # Independent sessions must resolve the same Discord ID and persisted license.
        for _ in range(2):
            self.db.close()
            self.db = sessionmaker(bind=self.engine)()
            _, req = self.flow()
            response = asyncio.run(callback(req, self.db))
            from http.cookies import SimpleCookie
            cookies = SimpleCookie()
            for header in response.headers.getlist('set-cookie'):
                cookies.load(header)
            result_cookie = cookies['lepost_oauth_result'].value
            completion_request = Request({'type':'http', 'headers':[
                (b'cookie', ('lepost_oauth_result=' + result_cookie).encode())]})
            token = json.loads(complete(completion_request, self.db).body)['token']
            uid = serializer.loads(token)['uid']
            self.assertEqual(uid, customer_id)
            profile = me(self.db.get(User, uid), self.db)
            self.assertTrue(profile['has_license'])
            self.assertFalse(profile['expired'])
            self.assertEqual(profile['plan_name'], 'starter')
            self.assertEqual(self.db.query(DiscordIdentity).count(), 1)

    def test_user_search_and_sort_use_discord_identity(self):
        from app.api import admin_list_users_paginated
        owner = User(username='owner_sort_test', password_hash=hash_pw('secret123'), is_admin=True)
        first = User(username='discord_z', password_hash=hash_pw('secret123'))
        second = User(username='discord_a', password_hash=hash_pw('secret123'))
        self.db.add_all([owner, first, second]); self.db.flush()
        self.db.add_all([
            DiscordIdentity(discord_id='10001',user_id=first.id,display_name='Alpha',avatar=''),
            DiscordIdentity(discord_id='10002',user_id=second.id,display_name='Zulu',avatar='')])
        self.db.commit()
        result = admin_list_users_paginated(search='1000', sort='username_asc', user=owner, db=self.db)
        self.assertEqual([u['discord_name'] for u in result['items']], ['Alpha', 'Zulu'])
        result = admin_list_users_paginated(search='Alpha', user=owner, db=self.db)
        self.assertEqual([u['id'] for u in result['items']], [first.id])
        result = admin_list_users_paginated(search='10002', user=owner, db=self.db)
        self.assertEqual([u['id'] for u in result['items']], [second.id])

    def test_label_cannot_claim_mismatched_limits(self):
        admin = User(username='owner', password_hash=hash_pw('secret123'), is_admin=True)
        self.db.add(admin); self.db.commit()
        with self.assertRaises(HTTPException):
            admin_patch_user(admin.id, UserPatch(plan_name='starter', add_days=7, max_accounts=99, max_queries=20), admin, self.db)
