import asyncio
import json
import os
import unittest
from unittest.mock import patch
from datetime import timedelta

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
os.environ['TOKEN_ENC_SECRET'] = 'lepost-tests-only-token-secret'
from app import bulk_start
from app.api import start_queries_sequentially, update_query, QueryPatch
from app.models import Base, engine, SessionLocal, User, Account, Query, UserLicense, utcnow


class BypassStartQueueTests(unittest.IsolatedAsyncioTestCase):
    query_type = "bypass"
    async def asyncSetUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.user = User(username='buyer', password_hash='fixture')
        other = User(username='other', password_hash='fixture')
        self.db.add_all([self.user, other]); self.db.flush()
        self.db.add(UserLicense(user_id=self.user.id, expires_at=utcnow()+timedelta(days=7), allow_bypass=self.query_type == "bypass"))
        accounts = [Account(owner_id=self.user.id, label=str(i), token_enc='fixture') for i in range(2)]
        foreign = Account(owner_id=other.id, label='other', token_enc='fixture')
        self.db.add_all(accounts + [foreign]); self.db.flush()
        targets = json.dumps([{'account_id': a.id} for a in (accounts if self.query_type == 'bypass' else accounts[:1])])
        self.queries = [Query(query_type=self.query_type, channel_id=str(100000+i), bypass_data=targets, status='stopped', delay_min=120) for i in range(3)]
        self.foreign = Query(query_type=self.query_type, channel_id='999999', bypass_data=json.dumps([{'account_id':foreign.id}]), status='stopped')
        self.db.add_all(self.queries + [self.foreign]); self.db.commit()
        bulk_start._jobs.clear(); bulk_start._tasks.clear()

    async def asyncTearDown(self):
        await bulk_start.cancel(self.user.id, self.query_type)
        bulk_start._jobs.clear(); bulk_start._tasks.clear()
        self.db.close()

    async def test_activation_is_ordered_and_preserves_bypass_settings(self):
        # A full batch must preserve ID order without concurrent activation.
        for index in range(37):
            query = Query(query_type=self.query_type, channel_id=str(200000+index),
                          bypass_data=self.queries[0].bypass_data, status='stopped', delay_min=120)
            self.db.add(query)
            self.queries.append(query)
        self.db.commit()
        calls = []
        from app.api import update_query as actual_update
        def record(qid, inp, user, db):
            calls.append(qid)
            return actual_update(qid, inp, user, db)
        with patch('app.api.update_query', side_effect=record), patch.object(bulk_start, 'START_GAP_SECONDS', 0):
            first = await start_queries_sequentially(self.query_type, self.user, self.db)
            again = await start_queries_sequentially(self.query_type, self.user, self.db)
            self.assertEqual(first, again)
            await bulk_start._tasks[(self.user.id, self.query_type)]
        self.db.expire_all()
        self.assertEqual(calls, [q.id for q in self.queries])
        self.assertEqual(self.foreign.status, 'stopped')
        self.assertTrue(all(q.delay_min == 120 and len(json.loads(q.bypass_data)) == (2 if self.query_type == 'bypass' else 1) for q in self.queries))
        self.assertEqual(bulk_start.status(self.user.id, self.query_type)['completed'], 40)

    async def test_cancel_leaves_remaining_queries_stopped(self):
        await start_queries_sequentially(self.query_type, self.user, self.db)
        await asyncio.sleep(0)
        await bulk_start.cancel(self.user.id, self.query_type)
        self.db.expire_all()
        self.assertEqual([q.status for q in self.queries], ['active', 'stopped', 'stopped'])
        self.assertFalse(bulk_start.status(self.user.id, self.query_type)['active'])

    async def test_access_revocation_stops_remaining_queue(self):
        with patch.object(bulk_start, 'START_GAP_SECONDS', 0.02):
            await start_queries_sequentially(self.query_type, self.user, self.db)
            await asyncio.sleep(0)
            self.db.query(UserLicense).filter_by(user_id=self.user.id).update({'expires_at':utcnow()-timedelta(days=1)})
            self.db.commit()
            await bulk_start._tasks[(self.user.id, self.query_type)]
        self.db.expire_all()
        self.assertEqual([q.status for q in self.queries], ['active', 'stopped', 'stopped'])

    async def test_manual_start_does_not_create_a_bulk_queue(self):
        for query in self.queries[:2]:
            update_query(query.id, QueryPatch(status='active'), self.user, self.db)
        self.assertEqual([q.status for q in self.queries], ['active', 'active', 'stopped'])
        self.assertFalse(bulk_start.status(self.user.id, self.query_type)['active'])
        self.assertEqual(bulk_start.START_GAP_SECONDS, 10)


class AutoStartQueueTests(BypassStartQueueTests):
    query_type = "auto"
