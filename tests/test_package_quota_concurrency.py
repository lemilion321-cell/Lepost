"""Use an isolated database; QUOTA_TEST_DB_URL may point to a disposable PostgreSQL DB."""
import asyncio
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app import api
from app.auto_reply import AutoReplyClaim, AutoReplySetting  # register tables before creating the test database
from app.models import Account, Base, Query, User, UserLicense, utcnow


class PackageQuotaConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        url = os.getenv('QUOTA_TEST_DB_URL') or 'sqlite:///' + self.temp.name + '/quota.db'
        if os.getenv('QUOTA_TEST_DB_URL'):
            parsed = make_url(url)
            if parsed.get_backend_name() != 'postgresql' or parsed.host not in ('localhost', '127.0.0.1') or parsed.database != 'quota_test':
                raise ValueError('QUOTA_TEST_DB_URL must be a disposable local PostgreSQL database named quota_test')
        self.engine = create_engine(url, connect_args={'timeout': 20} if url.startswith('sqlite') else {})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        db = self.Session()
        user = User(username='quota-test-user', password_hash='test', is_admin=False)
        db.add(user)
        db.flush()
        self.uid = user.id
        db.add(UserLicense(user_id=user.id, expires_at=utcnow() + timedelta(days=7), max_accounts=2, max_queries=20))
        account = Account(owner_id=user.id, label='first', token_enc='test')
        db.add(account)
        db.commit()
        self.aid = account.id
        db.close()

    def tearDown(self):
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()
        self.temp.cleanup()

    def test_simultaneous_account_additions_leave_only_one_available_slot(self):
        gate = threading.Barrier(2, timeout=10)
        class FakeDiscord:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def me(self):
                gate.wait()
                return {'username': 'test', 'id': '123456'}

        def add(label):
            db = self.Session()
            try:
                user = db.get(User, self.uid)
                asyncio.run(api.add_account(api.AccountIn(label=label, token='testtoken12345'), user=user, db=db))
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code
            finally:
                db.close()

        with patch.object(api, 'Discord', FakeDiscord), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(add, ('second', 'third')))
        self.assertEqual(sorted(results), [200, 403])
        with self.Session() as db:
            self.assertEqual(db.query(Account).filter_by(owner_id=self.uid).count(), 2)

    def test_simultaneous_duplicate_accounts_are_rejected_with_quota_available(self):
        with self.Session() as db:
            db.query(UserLicense).filter_by(user_id=self.uid).update({'max_accounts': 3})
            db.commit()
        gate = threading.Barrier(2, timeout=10)

        class FakeDiscord:
            def __init__(self, *args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def me(self):
                gate.wait()
                return {'username': 'test', 'id': '123456'}

        def add(label):
            with self.Session() as db:
                try:
                    user = db.get(User, self.uid)
                    asyncio.run(api.add_account(api.AccountIn(label=label, token='testtoken12345'), user=user, db=db))
                    return 200
                except HTTPException as error:
                    db.rollback()
                    return error.status_code

        with patch.object(api, 'Discord', FakeDiscord), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(add, ('second', 'third')))
        self.assertEqual(sorted(results), [200, 409])
        with self.Session() as db:
            self.assertEqual(db.query(Account).filter_by(owner_id=self.uid).count(), 2)
            self.assertEqual(db.query(Account).filter_by(owner_id=self.uid, dc_id='123456').count(), 1)

    def test_simultaneous_schedule_additions_leave_only_one_available_slot(self):
        with self.Session() as db:
            user = db.get(User, self.uid)
            for number in range(19):
                api.add_query(api.QueryIn(query_type='auto', bypass_data=[api.TargetIn(account_id=self.aid)],
                    channel_id='123456789012345', channel_name=f'test-{number}', content='test'), user=user, db=db)

        gate = threading.Barrier(2, timeout=10)
        original_lock = api._lock_active_license
        def synchronized_lock(db, user):
            gate.wait()
            return original_lock(db, user)

        def add(number):
            db = self.Session()
            try:
                user = db.get(User, self.uid)
                api.add_query(api.QueryIn(query_type='auto', bypass_data=[api.TargetIn(account_id=self.aid)],
                    channel_id='123456789012346', channel_name=f'new-{number}', content='test'), user=user, db=db)
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code
            finally:
                db.close()

        with patch.object(api, '_lock_active_license', synchronized_lock), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(add, (1, 2)))
        self.assertEqual(sorted(results), [200, 403])
        with self.Session() as db:
            self.assertEqual(db.query(Query).count(), 20)

    def test_admin_can_increase_the_customer_quota(self):
        class FakeDiscord:
            def __init__(self, token, *args): self.token = token
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def me(self): return {'username': 'test', 'id': str(sum(map(ord, self.token)))}

        with self.Session() as db, patch.object(api, 'Discord', FakeDiscord):
            customer = db.get(User, self.uid)
            admin = User(username='quota-admin', password_hash='test', is_admin=True)
            db.add(admin)
            db.commit()
            asyncio.run(api.add_account(api.AccountIn(label='second', token='testtoken12345'), user=customer, db=db))
            with self.assertRaises(HTTPException):
                asyncio.run(api.add_account(api.AccountIn(label='third', token='distincttoken12345'), user=customer, db=db))
            db.rollback()
            schedule = api.QueryIn(query_type='auto', bypass_data=[api.TargetIn(account_id=self.aid)],
                                   channel_id='123456789012345', content='test')
            for _ in range(20):
                api.add_query(schedule, user=customer, db=db)
            with self.assertRaises(HTTPException):
                api.add_query(schedule, user=customer, db=db)
            db.rollback()
            api.admin_patch_user(self.uid, api.UserPatch(max_accounts=3, max_queries=21), user=admin, db=db)
            asyncio.run(api.add_account(api.AccountIn(label='third', token='distincttoken12345'), user=customer, db=db))
            api.add_query(schedule, user=customer, db=db)
            self.assertEqual(db.query(Account).filter_by(owner_id=self.uid).count(), 3)
            self.assertEqual(db.query(Query).count(), 21)
            self.assertEqual(db.query(UserLicense).filter_by(user_id=self.uid).one().max_queries, 21)

    def test_schedule_rechecks_account_after_concurrent_deletion(self):
        entered, release = threading.Event(), threading.Event()
        original_lock = api._lock_active_license
        def paused_lock(db, user):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('Deletion did not complete')
            return original_lock(db, user)

        def add():
            db = self.Session()
            try:
                user = db.get(User, self.uid)
                api.add_query(api.QueryIn(query_type='auto', bypass_data=[api.TargetIn(account_id=self.aid)],
                    channel_id='123456789012346', content='test'), user=user, db=db)
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code
            finally:
                db.close()

        with patch.object(api, '_lock_active_license', paused_lock), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(add)
            try:
                self.assertTrue(entered.wait(10))
                with self.Session() as db:
                    api.del_account(self.aid, user=db.get(User, self.uid), db=db)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=10), 403)
        with self.Session() as db:
            self.assertEqual(db.query(Query).count(), 0)
