import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'identity-concurrency-test-only')
os.environ.setdefault('TOKEN_ENC_SECRET', 'identity-concurrency-test-only')

from fastapi import HTTPException
from app import api


class IdentityConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.result = {'id': '123456', 'username': 'fixture'}
        self.error = None
        self.calls = []
        self.closed = 0

        async def me():
            self.entered.set()
            await self.release.wait()
            if self.error is not None:
                raise self.error
            return dict(self.result)

        def client(token, proxy):
            dc = MagicMock()
            dc.__aenter__ = AsyncMock(return_value=dc)

            async def close(*args):
                self.closed += 1

            dc.__aexit__ = AsyncMock(side_effect=close)
            dc.me = AsyncMock(side_effect=me)
            self.calls.append((token, proxy, dc))
            return dc

        self.fake_discord = patch.object(api, 'Discord', side_effect=client)
        self.fake_discord.start()
        self.addCleanup(self.fake_discord.stop)

    async def asyncTearDown(self):
        self.release.set()
        tasks = list(getattr(api, '_account_identity_tasks', {}).values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertEqual(getattr(api, '_account_identity_tasks', {}), {})

    async def start(self, awaitable):
        task = asyncio.create_task(awaitable)
        await asyncio.wait_for(self.entered.wait(), timeout=2)
        return task

    async def finish(self, *tasks, exceptions=False):
        self.release.set()
        return await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=exceptions), timeout=2)

    async def test_simultaneous_precheck_and_save_share_one_request(self):
        first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_precheck'))
        second = asyncio.create_task(api._account_identity(1, 'fictional-token', '', 'account_add'))
        await asyncio.sleep(0)
        self.assertEqual(len(self.calls), 1)
        a, b = await self.finish(first, second)
        self.assertEqual(a, b)
        self.assertIsNot(a, b)
        self.assertEqual(self.closed, 1)

    async def test_reverse_order_and_many_waiters_still_make_one_request(self):
        first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_add'))
        others = [asyncio.create_task(api._account_identity(
            1, 'fictional-token', '', 'account_precheck')) for _ in range(20)]
        results = await self.finish(first, *others)
        self.assertEqual(len(results), 21)
        self.assertEqual(len(self.calls), 1)

    async def test_completed_results_are_not_cached(self):
        self.release.set()
        await api._account_identity(1, 'fictional-token', '', 'account_precheck')
        await api._account_identity(1, 'fictional-token', '', 'account_add')
        self.assertEqual(len(self.calls), 2)

    async def test_proxy_user_and_credential_are_isolated(self):
        tasks = [asyncio.create_task(api._account_identity(user, token, proxy, 'account_precheck'))
                 for user, token, proxy in [
                     (1, 'fictional-token', ''),
                     (1, 'fictional-token', 'http://fixture:password@proxy.invalid:8000'),
                     (2, 'fictional-token', ''),
                     (1, 'different-fictional-token', ''),
                 ]]
        await self.finish(*tasks)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[1][1], 'http://fixture:password@proxy.invalid:8000')

    async def test_cancelling_creator_preserves_shared_validation(self):
        first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_precheck'))
        second = asyncio.create_task(api._account_identity(1, 'fictional-token', '', 'account_add'))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(self.closed, 0)
        self.assertEqual((await self.finish(second))[0]['id'], '123456')
        self.assertEqual(len(self.calls), 1)

    async def test_cancelling_follower_preserves_creator(self):
        first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_add'))
        second = asyncio.create_task(api._account_identity(1, 'fictional-token', '', 'account_precheck'))
        await asyncio.sleep(0)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        self.assertEqual((await self.finish(first))[0]['id'], '123456')
        self.assertEqual(self.closed, 1)

    async def test_upstream_failures_remain_failures(self):
        for status in (401, 403, 429, 'NETWORK'):
            with self.subTest(status=status):
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                before = len(self.calls)
                self.result = {'error': status, 'message': 'fixture failure'}
                first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_precheck'))
                second = asyncio.create_task(api._account_identity(1, 'fictional-token', '', 'account_add'))
                a, b = await self.finish(first, second)
                self.assertEqual(a['error'], status)
                self.assertEqual(b['error'], status)
                self.assertEqual(len(self.calls), before + 1)
                await asyncio.sleep(0)

    async def test_exception_cleans_up_and_next_check_can_run(self):
        self.error = RuntimeError('fixture failure')
        first = await self.start(api._account_identity(1, 'fictional-token', '', 'account_precheck'))
        second = asyncio.create_task(api._account_identity(1, 'fictional-token', '', 'account_add'))
        results = await self.finish(first, second, exceptions=True)
        self.assertTrue(all(isinstance(r, RuntimeError) for r in results))
        await asyncio.sleep(0)
        self.assertEqual(api._account_identity_tasks, {})
        self.error = None
        await api._account_identity(1, 'fictional-token', '', 'account_add')
        self.assertEqual(len(self.calls), 2)

    async def test_shared_log_does_not_expose_token_or_proxy(self):
        token = 'fictional-sensitive-token'
        proxy = 'http://private-user:private-password@proxy.invalid:8000'
        first = await self.start(api._account_identity(1, token, proxy, 'account_precheck'))
        with self.assertLogs('autopost.api', level='INFO') as logs:
            second = asyncio.create_task(api._account_identity(1, token, proxy, 'account_add'))
            await self.finish(first, second)
        output = '\n'.join(logs.output)
        self.assertIn('identity_validation_shared', output)
        self.assertNotIn(token, output)
        self.assertNotIn(proxy, output)
        self.assertNotIn('private-password', output)

    async def test_actual_precheck_and_add_routes_share_validation(self):
        user = SimpleNamespace(id=1, is_admin=True)
        db = MagicMock()
        db.add.side_effect = lambda account: setattr(account, 'id', 123)
        token = 'fictional-route-credential'
        with patch.object(api, '_require_active_license'):
            first = await self.start(api.check_token(api.TokenCheckIn(token=token), user, db))
            second = asyncio.create_task(api.add_account(api.AccountIn(label='fixture', token=token), user, db))
            checked, saved = await self.finish(first, second)
        self.assertTrue(checked['valid'])
        self.assertEqual(saved['id'], 123)
        self.assertEqual(len(self.calls), 1)
        db.commit.assert_called_once()

    async def test_actual_precheck_and_replace_routes_share_validation(self):
        user = SimpleNamespace(id=1, is_admin=True)
        account = SimpleNamespace(id=4, label='fixture', discord_username='old', proxy='')
        db = MagicMock()
        db.query.return_value.all.return_value = []
        token = 'fictional-route-credential'
        with patch.object(api, '_get_account', return_value=account), \
                patch.object(api, 'effective_account_proxy', return_value=''):
            first = await self.start(api.check_token(api.TokenCheckIn(token=token), user, db))
            second = asyncio.create_task(api.patch_account(4, api.AccountPatch(token=token), user, db))
            checked, saved = await self.finish(first, second)
        self.assertTrue(checked['valid'])
        self.assertEqual(saved['id'], 4)
        self.assertEqual(len(self.calls), 1)
        db.commit.assert_called_once()

    async def test_rejected_identity_is_not_saved_by_add_route(self):
        self.result = {'error': 401, 'message': 'fixture rejected',
                       'auth_failure': True, 'source': 'upstream'}
        user = SimpleNamespace(id=1, is_admin=True)
        db = MagicMock()
        token = 'fictional-route-credential'
        with patch.object(api, '_require_active_license'):
            first = await self.start(api.check_token(api.TokenCheckIn(token=token), user, db))
            second = asyncio.create_task(api.add_account(api.AccountIn(label='fixture', token=token), user, db))
            checked, error = await self.finish(first, second, exceptions=True)
        self.assertIs(checked['valid'], False)
        self.assertIsInstance(error, HTTPException)
        self.assertEqual(error.status_code, 400)
        self.assertEqual(len(self.calls), 1)
        db.add.assert_not_called()
        db.commit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
