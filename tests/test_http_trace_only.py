import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app import discord_client as dc
from app import token_diagnostics as td


class HttpTraceOnlyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        dc._denied_credentials.clear()
        self.client = dc.Discord('fictional-secret-token', 'http://user:proxy-secret@invalid')
        self.client.trace_origin = 'account_replace'
        self.client.trace_account_id = 4
        self.client.session = MagicMock()

    def tearDown(self):
        dc._denied_credentials.clear()

    def response(self, status, body='{}'):
        result = MagicMock(status=status, headers={})
        result.text = AsyncMock(return_value=body)
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=result)
        context.__aexit__ = AsyncMock(return_value=False)
        self.client.session.request.return_value = context

    def rows(self, capture):
        return [json.loads(record.getMessage().split('HTTP_TRACE ', 1)[1])
                for record in capture.records if record.getMessage().startswith('HTTP_TRACE ')]

    async def test_identity_save_reference_and_unchanged_request(self):
        self.response(200, '{"id":"fixture"}')
        with self.assertLogs(td._http_log, level='INFO') as capture:
            result = await self.client.me()
            td.trace_token(self.client.token, 'saved', origin='account_replace',
                           account_id=4, stored_match=True,
                           stored_reference=td.token_reference(self.client.token))
        self.assertEqual(result, {'id': 'fixture'})
        self.client.session.request.assert_called_once_with('GET', dc.DISCORD_API + '/users/@me')
        rows = self.rows(capture)
        self.assertEqual([row['event'] for row in rows], ['begin', 'response'])
        self.assertEqual(rows[0]['request_id'], rows[1]['request_id'])
        self.assertTrue(all(row['token_ref'] == td.token_reference(self.client.token) for row in rows))
        self.assertEqual(rows[1]['status'], 200)
        self.assertEqual(rows[1]['account_id'], 4)
        self.assertGreaterEqual(rows[1]['elapsed_ms'], 0)

    async def test_401_cache_does_not_add_requests(self):
        self.response(401)
        with self.assertLogs(td._http_log, level='INFO') as capture:
            self.assertEqual((await self.client.me())['error'], 401)
            self.assertEqual((await self.client.me())['error'], 401)
        self.client.session.request.assert_called_once()
        rows = self.rows(capture)
        self.assertEqual([r['event'] for r in rows], ['begin', 'response', 'denied'])
        self.assertEqual(rows[-1]['source'], 'cache')

    async def test_403_does_not_change_cache_policy(self):
        self.response(403)
        with self.assertLogs(td._http_log, level='INFO'):
            self.assertEqual((await self.client.me())['error'], 403)
            self.assertEqual((await self.client.me())['error'], 403)
        self.assertEqual(self.client.session.request.call_count, 2)
        self.assertIsNone(dc._denial_status(self.client.token))

    async def test_no_headers_bodies_proxy_password_or_raw_urls_logged(self):
        secret = self.client.token
        self.response(200, '{"secret":"response-secret"}')
        payload = {'content': 'private-message'}
        with self.assertLogs(td._http_log, level='INFO') as capture:
            await self.client._req('POST', '/private/' + secret,
                                   json=payload, headers={'Cookie': 'private-cookie'})
        output = '\n'.join(capture.output)
        for value in [secret, 'response-secret', 'private-message', 'private-cookie', 'proxy-secret']:
            self.assertNotIn(value, output)
        self.assertEqual(self.rows(capture)[0]['route'], 'other')
        self.client.session.request.assert_called_once_with(
            'POST', dc.DISCORD_API + '/private/' + secret,
            json=payload, headers={'Cookie': 'private-cookie'})

    async def test_network_failure_keeps_result_and_hides_exception(self):
        self.client.session.request.side_effect = RuntimeError('private-exception')
        with self.assertLogs(td._http_log, level='INFO') as capture:
            result = await self.client.me()
        self.assertEqual(result['error'], 'NETWORK')
        self.assertEqual([r['event'] for r in self.rows(capture)], ['begin', 'exception'])
        self.assertNotIn('private-exception', '\n'.join(capture.output))

    async def test_cancellation_is_still_propagated(self):
        self.client.session.request.side_effect = asyncio.CancelledError()
        with self.assertLogs(td._http_log, level='INFO') as capture:
            with self.assertRaises(asyncio.CancelledError):
                await self.client.me()
        self.assertEqual([r['event'] for r in self.rows(capture)], ['begin', 'cancelled'])

    async def test_logging_or_reference_failure_does_not_fail_request(self):
        self.response(200)
        with patch.object(td._http_log, 'info', side_effect=RuntimeError('broken log')):
            self.assertEqual(await self.client.me(), {})
        with patch.object(td, 'token_reference', side_effect=RuntimeError('broken reference')):
            self.assertEqual(await self.client.me(), {})
        self.assertEqual(self.client.session.request.call_count, 2)

    async def test_429_retry_policy_unchanged(self):
        self.response(429, '{"retry_after":1}')
        with patch.object(dc.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            with self.assertLogs(td._http_log, level='INFO') as capture:
                result = await self.client.me()
        self.assertEqual(result['error'], 429)
        self.assertEqual(self.client.session.request.call_count, dc.MAX_RETRY_429 + 1)
        self.assertEqual(sleep.await_count, dc.MAX_RETRY_429)
        starts = [r for r in self.rows(capture) if r['event'] == 'begin']
        self.assertEqual([r['attempt'] for r in starts], list(range(dc.MAX_RETRY_429 + 1)))


if __name__ == '__main__':
    unittest.main()
