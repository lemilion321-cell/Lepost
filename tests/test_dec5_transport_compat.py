"""December-5 transport defaults without removing quota or credential guards."""
import os
os.environ.setdefault('DB_URL','sqlite://')
os.environ.setdefault('JWT_SECRET','transport-compat-tests-only')
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from app import api
from app.discord_client import Discord
from config import PROXY_POOL


class TransportCompatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool=list(PROXY_POOL)
        PROXY_POOL[:]=['http://UNSELECTED_PROXY.invalid:8000']
        self.user=SimpleNamespace(id=1,is_admin=True)
        self.db=MagicMock()
        self.db.add.side_effect=lambda account:setattr(account,'id',9)
        self.identity=patch.object(api,'_account_identity',new_callable=AsyncMock,
            return_value={'id':'123456','username':'fixture'})
        self.check=self.identity.start()
    def tearDown(self):
        self.identity.stop();PROXY_POOL[:]=self.pool

    async def test_precheck_uses_direct_transport_when_proxy_input_is_empty(self):
        result=await api.check_token(api.TokenCheckIn(token='FICTIONAL_TOKEN'),self.user,self.db)
        self.assertTrue(result['valid'])
        self.check.assert_awaited_once_with(1,'FICTIONAL_TOKEN','')

    async def test_add_does_not_assign_or_store_an_unselected_proxy(self):
        result=await api.add_account(api.AccountIn(label='Fixture',token='FICTIONAL_TOKEN'),self.user,self.db)
        self.check.assert_awaited_once_with(1,'FICTIONAL_TOKEN','')
        account=self.db.add.call_args.args[0]
        self.assertEqual(account.proxy,'')
        self.assertFalse(result['proxy'])
        self.assertEqual(api._dec_token(account.token_enc),'FICTIONAL_TOKEN')

    async def test_replacement_validates_with_the_same_empty_proxy_it_keeps(self):
        account=SimpleNamespace(id=9,label='Fixture',proxy='',dc_id='',dc_avatar='',discord_username='old')
        self.db.query.return_value.all.return_value=[]
        with patch.object(api,'_get_account',return_value=account),patch.object(api,'effective_account_proxy',return_value=''):
            await api.patch_account(9,api.AccountPatch(token='FICTIONAL_TOKEN'),self.user,self.db)
        self.check.assert_awaited_once_with(1,'FICTIONAL_TOKEN','')
        self.assertEqual(account.proxy,'')

    async def test_explicit_proxy_is_preserved(self):
        proxy='http://SELECTED_PROXY.invalid:8000'
        result=await api.add_account(api.AccountIn(label='Fixture',token='FICTIONAL_TOKEN',proxy=proxy),self.user,self.db)
        self.check.assert_awaited_once_with(1,'FICTIONAL_TOKEN',proxy)
        self.assertTrue(result['proxy'])
        self.assertEqual(self.db.add.call_args.args[0].proxy,proxy)

    async def test_replacement_keeps_existing_licensed_proxy(self):
        proxy='http://EXISTING_PROXY.invalid:8000'
        account=SimpleNamespace(id=9,label='Fixture',proxy=proxy,dc_id='',dc_avatar='',discord_username='old')
        self.db.query.return_value.all.return_value=[]
        with patch.object(api,'_get_account',return_value=account),patch.object(api,'effective_account_proxy',return_value=proxy):
            await api.patch_account(9,api.AccountPatch(token='FICTIONAL_TOKEN'),self.user,self.db)
        self.check.assert_awaited_once_with(1,'FICTIONAL_TOKEN',proxy)
        self.assertEqual(account.proxy,proxy)

    async def test_client_entry_does_not_sleep_or_issue_a_preflight_request(self):
        session=MagicMock();session.close=AsyncMock()
        with patch('app.discord_client.aiohttp.ClientSession',return_value=session) as factory,patch(
                'app.discord_client.asyncio.sleep',new_callable=AsyncMock) as sleep:
            async with Discord('FICTIONAL_TOKEN') as client:
                self.assertIs(client.session,session)
                session.request.assert_not_called()
            sleep.assert_not_awaited()
            self.assertEqual(factory.call_args.kwargs['headers']['Authorization'],'FICTIONAL_TOKEN')
            self.assertIsNone(factory.call_args.kwargs['connector'])
            session.close.assert_awaited_once()
