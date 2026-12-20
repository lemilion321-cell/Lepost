"""Classification diagnostics never expose credentials or response bodies."""
import os
os.environ.setdefault('DB_URL','sqlite://')
os.environ.setdefault('JWT_SECRET','classification-diagnostics-tests-only')
import unittest
from unittest.mock import AsyncMock,MagicMock
from app.discord_client import Discord
from config import DISCORD_API

class ClassificationDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloudflare_body_and_proxy_credentials_are_not_logged(self):
        secret='FICTIONAL_PRIVATE_RESPONSE'
        response=MagicMock(status=403,headers={'Content-Type':'text/html'},url=DISCORD_API+'/users/@me')
        response.text=AsyncMock(return_value='<html>Cloudflare Error 1010 '+secret+'</html>')
        context=MagicMock();context.__aenter__=AsyncMock(return_value=response);context.__aexit__=AsyncMock(return_value=False)
        client=Discord('FICTIONAL_PRIVATE_TOKEN','http://private-user:private-password@proxy.invalid:8000')
        client.session=MagicMock();client.session.request.return_value=context
        with self.assertLogs('autopost.discord',level='WARNING') as logs:
            result=await client.me()
        output='\n'.join(logs.output)+str(result)
        for item in [secret,client.token,client.proxy,'private-password']:
            self.assertNotIn(item,output)
        self.assertEqual(result['error'],'BLOCKED_BY_CLOUDFLARE')
        client.session.request.assert_called_once()
