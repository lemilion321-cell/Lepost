"""Protocol rejection tests adapted to the current client, without a denial cache."""
import os
os.environ.setdefault('DB_URL','sqlite://')
os.environ.setdefault('JWT_SECRET','rejection-tests-only')
from unittest import IsolatedAsyncioTestCase
from app.discord_client import _classify_http_error, is_credential_rejection
from config import DISCORD_API

class RejectedCredentialTests(IsolatedAsyncioTestCase):
    async def test_only_discord_json_authentication_is_definitive(self):
        result=_classify_http_error(401,{'Content-Type':'application/json'},'{"message":"401: Unauthorized","code":40001}',DISCORD_API+'/users/@me')
        self.assertTrue(is_credential_rejection(result))
    async def test_cloudflare_permission_and_unconfirmed_responses_are_not_definitive(self):
        for status,headers,body in [
            (403,{'Content-Type':'text/html'},'<html>Cloudflare Error 1010</html>'),
            (403,{'Content-Type':'application/json'},'{"message":"Missing Access","code":50001}'),
            (401,{'Content-Type':'text/html'},'<html>Unauthorized</html>'),
        ]:
            self.assertFalse(is_credential_rejection(_classify_http_error(status,headers,body,DISCORD_API+'/users/@me')))
