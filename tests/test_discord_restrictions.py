import asyncio
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'lepost-tests-only-jwt-secret'
os.environ['TOKEN_ENC_SECRET'] = 'lepost-tests-only-token-secret'
from app import worker
from app.models import Base, engine, SessionLocal, User, Account, Query, UserLicense, utcnow
from app.discord_client import Discord


class DiscordRestrictionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        owner = User(username='owner', password_hash='fixture')
        other = User(username='other', password_hash='fixture')
        self.db.add_all([owner, other]); self.db.flush()
        self.owner_id = owner.id
        self.db.add(UserLicense(user_id=owner.id, expires_at=utcnow()+timedelta(days=7), allow_bypass=True))
        self.accounts = [Account(owner_id=owner.id if i < 2 else other.id, label=str(i), token_enc='fixture') for i in range(3)]
        self.db.add_all(self.accounts); self.db.flush()
        self.queries = []
        for ids in ([0], [0, 1], [1], [2]):
            query = Query(query_type='bypass' if len(ids)>1 else 'auto', channel_id='123456',
                          bypass_data=json.dumps([{'account_id':self.accounts[i].id, 'content':'test'} for i in ids]),
                          content='test', status='active')
            self.queries.append(query)
            self.db.add(query)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def run_rejected_post(self, message):
        send = AsyncMock(return_value={'error':403, 'message':message})
        class FakeDiscord:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        dc = FakeDiscord()
        dc.send = send
        account = {'id':self.accounts[0].id, 'label':'test', 'user':'test', 'token':'fixture', 'proxy':''}
        with patch.object(worker, 'Discord', return_value=dc), \
             patch.object(worker, '_load_acc', return_value=account), \
             patch.object(worker, '_channel_slowmode', AsyncMock(return_value=0)), \
             patch.object(worker, '_claim_account_channel', return_value=True), \
             patch('app.bulk_start.cancel', new_callable=AsyncMock) as cancel:
            cfg = worker._load_cfg(self.queries[0].id)
            result = await worker._post_once(cfg, 0)
        send.assert_awaited_once()
        return result, cancel

    async def test_account_restriction_stops_affected_queries_and_cancels_start_all(self):
        result, cancel = await self.run_rejected_post('Access to sending messages in server channels has been limited for the user')
        self.assertEqual(result, worker._POST_FORBIDDEN)
        self.db.expire_all()
        self.assertEqual([q.status for q in self.queries], ['stopped', 'stopped', 'active', 'active'])
        self.assertEqual({call.args for call in cancel.await_args_list}, {(self.owner_id, 'auto'), (self.owner_id, 'bypass')})

    async def test_channel_permission_error_does_not_pause_other_channels(self):
        result, cancel = await self.run_rejected_post('Missing Permissions')
        self.assertEqual(result, worker._POST_FORBIDDEN)
        cancel.assert_not_awaited()
        self.db.expire_all()
        self.assertEqual([q.status for q in self.queries[1:]], ['active'] * 3)

    async def test_worker_exits_after_forbidden_response(self):
        with patch.object(worker, '_validate_token', AsyncMock(return_value=True)), \
             patch.object(worker, '_load_acc', return_value={'token':'fixture'}), \
             patch.object(worker, '_initial_wait', return_value=0), \
             patch.object(worker, '_post_once', AsyncMock(return_value=worker._POST_FORBIDDEN)) as send:
            await asyncio.wait_for(worker.run_query_loop(self.queries[0].id), timeout=2)
        self.db.expire_all()
        self.assertEqual(self.queries[0].status, 'stopped')
        send.assert_awaited_once()

    async def test_typing_rejection_never_attempts_message_send(self):
        dc = Discord('fixture')
        dc._req = AsyncMock(return_value={'error':403,'message':'Access to sending messages in server channels has been limited for the user'})
        result = await dc.send('123456', 'test', {})
        self.assertEqual(result['error'], 403)
        dc._req.assert_awaited_once_with('POST', '/channels/123456/typing')

    async def test_stopping_during_typing_cancels_message_send(self):
        dc = Discord('fixture')
        dc._req = AsyncMock(return_value={})
        active = [True]
        async def stop_while_typing(_seconds):
            active[0] = False
        with patch('app.discord_client.asyncio.sleep', side_effect=stop_while_typing):
            result = await dc.send('123456', 'test', {}, can_send=lambda: active[0])
        self.assertEqual(result['error'], 'CANCELLED')
        dc._req.assert_awaited_once_with('POST', '/channels/123456/typing')

    async def test_existing_cooldown_survives_zero_channel_slowmode(self):
        from app.models import ChannelState
        self.db.add(ChannelState(account_id=self.accounts[0].id, channel_id='123456', next_allowed_at=utcnow()+timedelta(hours=1)))
        self.db.commit()
        send = AsyncMock()
        class FakeDiscord:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        dc = FakeDiscord()
        dc.send = send
        with patch.object(worker, 'Discord', return_value=dc), \
             patch.object(worker, '_load_acc', return_value={'token':'fixture','proxy':'','user':'test','label':'test'}), \
             patch.object(worker, '_channel_slowmode', AsyncMock(return_value=0)):
            await worker._post_once(worker._load_cfg(self.queries[0].id), 0)
        send.assert_not_awaited()
        self.assertGreater(worker._account_channel_cooldown_remaining(self.accounts[0].id, '123456'), 3500)

    async def test_retry_after_longer_than_six_hours_is_preserved(self):
        class Response:
            status = 429
            headers = {}
            async def text(self): return json.dumps({'message':'Rate limited','retry_after':28800})
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        from unittest.mock import Mock
        dc = Discord('fixture')
        dc.session = Mock()
        dc.session.request.return_value = Response()
        with patch('app.discord_client.asyncio.sleep', new_callable=AsyncMock) as sleep:
            result = await dc._req('POST', '/channels/123456/messages')
        self.assertEqual(result['retry_after'], 28800)
        dc.session.request.assert_called_once()
        sleep.assert_not_awaited()

    async def test_typing_rate_limit_does_not_attempt_message_send(self):
        dc = Discord('fixture')
        dc._req = AsyncMock(return_value={'error':429,'message':'Rate limited','retry_after':120})
        result = await dc.send('123456', 'test', {})
        self.assertEqual(result['retry_after'], 120)
        dc._req.assert_awaited_once_with('POST', '/channels/123456/typing')

    async def test_global_limit_blocks_other_clients_for_same_credential(self):
        from unittest.mock import Mock
        from app.discord_client import _global_retry_deadlines
        class Response:
            status = 429
            headers = {}
            async def text(self):
                return json.dumps({'global':True, 'message':'Rate limited', 'retry_after':120})
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        first = Discord('global-limit-fixture')
        second = Discord('global-limit-fixture')
        first.session = Mock()
        first.session.request.return_value = Response()
        second.session = Mock()
        try:
            with patch('app.discord_client.time.monotonic', return_value=1000):
                result = await first._req('POST', '/channels/123456/messages')
                blocked = await second._req('GET', '/users/@me')
            self.assertTrue(result['global'])
            self.assertEqual(blocked['retry_after'], 120)
            second.session.request.assert_not_called()
            # Once the instructed deadline expires, the normal HTTP path is restored.
            class Success(Response):
                status = 200
                async def text(self): return '{"id":"fixture"}'
            second.session.request.return_value = Success()
            with patch('app.discord_client.time.monotonic', return_value=1121):
                success = await second._req('GET', '/users/@me')
            self.assertEqual(success['id'], 'fixture')
            second.session.request.assert_called_once()
        finally:
            _global_retry_deadlines.pop(first._rate_limit_key, None)

    async def test_channel_rate_limit_does_not_set_global_deadline(self):
        from unittest.mock import Mock
        from app.discord_client import _global_retry_deadlines
        class Response:
            status = 429
            headers = {}
            async def text(self): return json.dumps({'retry_after':120, 'global':False})
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        dc = Discord('channel-limit-fixture')
        dc.session = Mock()
        dc.session.request.return_value = Response()
        result = await dc._req('POST', '/channels/123456/messages')
        self.assertEqual(result['retry_after'], 120)
        self.assertNotIn(dc._rate_limit_key, _global_retry_deadlines)
