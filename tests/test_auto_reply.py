import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

os.environ["DB_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "lepost-tests-only-jwt-secret"
os.environ["TOKEN_ENC_SECRET"] = "lepost-tests-only-token-secret"

from fastapi import HTTPException
from app.models import Account, Base, SessionLocal, User, UserLicense, engine, utcnow
from app.auto_reply import (AutoReplyClaim, AutoReplyInput, AutoReplySetting,
                            ReplyGateway, claim_reply, get_settings, save_settings)


class AutoReplyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()
        self.owner = User(username="owner", password_hash="hash")
        self.other = User(username="other", password_hash="hash")
        self.db.add_all([self.owner, self.other])
        self.db.flush()
        self.account = Account(owner_id=self.owner.id, label="test", token_enc="test")
        self.db.add_all([self.account, UserLicense(user_id=self.owner.id,
                         expires_at=utcnow() + timedelta(days=1), allow_auto_reply=True)])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_settings_are_owned_and_validated(self):
        with self.assertRaises(HTTPException) as err:
            get_settings(self.account.id, user=self.other, db=self.db)
        self.assertEqual(err.exception.status_code, 404)
        with self.assertRaises(HTTPException):
            save_settings(self.account.id, AutoReplyInput(enabled=True, message="  "), user=self.owner, db=self.db)
        save_settings(self.account.id, AutoReplyInput(enabled=True, message="hello"), user=self.owner, db=self.db)
        self.assertEqual(get_settings(self.account.id, user=self.owner, db=self.db)["message"], "hello")

    def test_claim_deduplicates_and_honors_cooldown_suspend(self):
        save_settings(self.account.id, AutoReplyInput(enabled=True, message="hello"), user=self.owner, db=self.db)
        self.assertEqual(claim_reply(self.account.id, "123", "1001"), "hello")
        self.assertIsNone(claim_reply(self.account.id, "123", "1001"))
        self.assertIsNone(claim_reply(self.account.id, "123", "1002"))
        self.assertEqual(claim_reply(self.account.id, "124", "1003"), "hello")
        self.owner.is_suspended = True
        self.db.commit()
        self.assertIsNone(claim_reply(self.account.id, "125", "1004"))

    async def test_gateway_filters_and_sends_dm_once(self):
        save_settings(self.account.id, AutoReplyInput(enabled=True, message="hello"), user=self.owner, db=self.db)
        gateway = ReplyGateway(self.account.id, "token", "")
        gateway.reply_enabled = True
        gateway._running = True
        gateway.self_id = "900"
        event = {"op": 0, "t": "MESSAGE_CREATE", "d": {"id": "1001", "channel_id": "1234", "author": {"id": "123"}}}
        ws = AsyncMock()
        with patch("app.auto_reply.Discord") as discord:
            client = discord.return_value.__aenter__.return_value
            client.get_channel = AsyncMock(return_value={"type": 1})
            client._req = AsyncMock(return_value={"id": "9000"})
            await gateway._handle(ws, event)
            await asyncio.gather(*gateway._pending)
            await gateway._handle(ws, event)
            await asyncio.gather(*gateway._pending)
            self.assertEqual(client._req.await_count, 1)
            event["d"]["guild_id"] = "77"
            await gateway._handle(ws, event)
            self.assertFalse(gateway._pending)


import asyncio
