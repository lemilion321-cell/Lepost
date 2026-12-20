import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault('DB_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', 'token-diagnostic-tests-only')
os.environ.setdefault('TOKEN_ENC_SECRET', 'token-diagnostic-tests-only')
from app import api
from app.discord_client import Discord, _denied_credentials
from app.models import Account, Base, SessionLocal, User, engine
from config import DISCORD_API
from app.token_diagnostics import token_reference, trace_token


def records(capture):
    return [json.loads(row.getMessage().split('TOKEN_FLOW ', 1)[1]) for row in capture.records]


class TokenDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _denied_credentials.clear()

    def tearDown(self):
        _denied_credentials.clear()

    def client(self, status):
        response = MagicMock(status=status, headers={'Content-Type':'application/json'}, url=DISCORD_API+'/users/@me')
        response.text = AsyncMock(return_value='{"id":"123456","username":"fixture","message":"401: Unauthorized","code":0}')
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        client = Discord('fictional-sensitive-credential', 'http://private-proxy-fixture')
        client.trace_origin = 'account_validate'
        client.trace_account_id = 4
        client.session = MagicMock()
        client.session.request.return_value = context
        return client

    async def test_source_is_distinguished_without_extra_requests(self):
        client = self.client(401)
        with self.assertLogs('autopost.token_flow', level='INFO') as captured:
            first = await client.me()
            second = await client.me()
        self.assertEqual(first['error'], 401)
        self.assertEqual(second['error'], 401)
        client.session.request.assert_called_once()
        rows = [row for row in records(captured) if row['event'] == 'response']
        self.assertEqual([row['source'] for row in rows], ['discord', 'cache'])
        self.assertEqual([row['account_id'] for row in rows], [4, 4])
        self.assertEqual(rows[0]['token_ref'], rows[1]['token_ref'])
        output = '\n'.join(captured.output)
        self.assertNotIn(client.token, output)
        self.assertNotIn(client.proxy, output)

    async def test_network_error_details_do_not_leak(self):
        client = self.client(200)
        private = client.token + ' private-cookie-and-proxy-password'
        client.session.request.side_effect = RuntimeError(private)
        with self.assertLogs('autopost.token_flow', level='INFO') as captured:
            result = await client.me()
        self.assertEqual(result['error'], 'NETWORK')
        self.assertEqual(records(captured)[-1]['source'], 'network')
        self.assertNotIn(private, '\n'.join(captured.output))
        client.session.request.assert_called_once()

    async def test_reference_is_consistent_without_printing_token_or_secret_fields(self):
        token = 'fictional-sensitive-credential'
        with self.assertLogs('autopost.token_flow', level='INFO') as captured:
            trace_token(token, 'response', origin=token, path='/private/'+token,
                        source='discord', status=401, account_id=4)
        row = records(captured)[0]
        self.assertEqual(row['token_ref'], token_reference(token))
        self.assertNotEqual(row['token_ref'], token_reference(token+'-other'))
        self.assertEqual(row['origin'], 'unspecified')
        self.assertEqual(row['route'], 'other')
        self.assertNotIn(token, '\n'.join(captured.output))

    async def test_logger_failure_does_not_interrupt_the_request(self):
        client = self.client(200)
        with patch('app.token_diagnostics._log.info', side_effect=RuntimeError('fixture logger error')):
            result = await client.me()
        self.assertEqual(result['id'], '123456')
        client.session.request.assert_called_once()

    async def test_unavailable_storage_check_is_not_reported_as_mismatch(self):
        account = MagicMock(token_enc='fictional-unreadable-storage', id=4)
        with self.assertLogs('autopost.token_flow', level='INFO') as captured:
            api._trace_saved_token(account, 'fictional-sensitive-credential', 'account_replace')
        self.assertNotIn('stored_match', records(captured)[0])
        self.assertNotIn(account.token_enc, '\n'.join(captured.output))

    async def test_save_and_replace_log_only_roundtrip_metadata(self):
        Base.metadata.create_all(engine)
        db = SessionLocal()
        try:
            for table in reversed(Base.metadata.sorted_tables):
                db.execute(table.delete())
            owner = User(username='trace-owner', password_hash='fixture', is_admin=True)
            db.add(owner); db.commit()
            client = MagicMock()
            client.__aenter__.return_value = client
            client.me = AsyncMock(return_value={'id':'123456', 'username':'fixture'})
            original = 'fictional-original-sensitive-credential'
            replacement = 'fictional-replacement-sensitive-credential'
            with patch('app.api.Discord', return_value=client), self.assertLogs('autopost.token_flow', level='INFO') as captured:
                result = await api.add_account(api.AccountIn(label='fixture', token=original), owner, db)
                await api.patch_account(result['id'], api.AccountPatch(token=replacement), owner, db)
            rows = records(captured)
            self.assertEqual([row['origin'] for row in rows], ['account_add','account_replace'])
            self.assertTrue(all(row['stored_match'] for row in rows))
            self.assertTrue(all(row['token_ref'] == row['stored_ref'] for row in rows))
            self.assertEqual(client.me.await_count, 2)
            output = '\n'.join(captured.output)
            self.assertNotIn(original, output)
            self.assertNotIn(replacement, output)
            self.assertNotIn(db.get(Account, result['id']).token_enc, output)
        finally:
            db.close()


if __name__ == '__main__':
    unittest.main()
