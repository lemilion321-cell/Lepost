import json
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ["DB_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "lepost-tests-only-jwt-secret"
os.environ["TOKEN_ENC_SECRET"] = "lepost-tests-only-token-secret"

from fastapi import HTTPException
from app.api import RpcIn, update_rpc
from app.models import Account, Base, SessionLocal, User, UserLicense, engine
from app.worker import _build_activities


class RpcTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()
        self.owner = User(username="rpc-owner", password_hash="hash")
        self.other = User(username="rpc-other", password_hash="hash")
        self.db.add_all([self.owner, self.other])
        self.db.flush()
        self.db.add(UserLicense(user_id=self.owner.id, allow_rpc=True))
        self.account = Account(owner_id=self.owner.id, label="rpc", token_enc="test")
        self.db.add(self.account)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    async def test_save_disable_ownership_and_invalid_json(self):
        config = {"enabled": True, "type": 2, "name": "Test", "details": "Detail",
                  "state": "State", "app_id": "123", "large_image": "asset",
                  "large_text": "Large", "small_image": "small", "small_text": "Small",
                  "btn1_label": "Open", "btn1_url": "https://example.com",
                  "elapsed": True, "elapsed_sec": 60}
        with patch("app.worker.restart_gateway", new_callable=AsyncMock) as restart:
            await update_rpc(self.account.id, RpcIn(rpc_json=json.dumps(config)), user=self.owner, db=self.db)
            self.db.refresh(self.account)
            self.assertEqual(json.loads(self.account.rpc_json), config)
            restart.assert_awaited_once_with(self.account.id)
            with self.assertRaises(HTTPException) as err:
                await update_rpc(self.account.id, RpcIn(rpc_json="{}"), user=self.other, db=self.db)
            self.assertEqual(err.exception.status_code, 404)
            with self.assertRaises(HTTPException):
                await update_rpc(self.account.id, RpcIn(rpc_json="{"), user=self.owner, db=self.db)
            config["enabled"] = False
            await update_rpc(self.account.id, RpcIn(rpc_json=json.dumps(config)), user=self.owner, db=self.db)
            self.db.refresh(self.account)
            self.assertEqual(json.loads(self.account.rpc_json), config)
            self.assertEqual(_build_activities(self.account.rpc_json), [])

    def test_activity_fields_reach_gateway_payload(self):
        config = {"enabled": True, "type": 2, "name": "Test", "details": "Detail",
                  "state": "State", "app_id": "123", "large_image": "asset",
                  "large_text": "Large", "small_image": "small", "small_text": "Small",
                  "btn1_label": "Open", "btn1_url": "https://example.com",
                  "elapsed": True, "elapsed_sec": 60}
        with patch("app.worker.time.time", return_value=1000):
            activity = _build_activities(json.dumps(config))[0]
        self.assertEqual(activity["name"], "Test")
        self.assertEqual(activity["type"], 2)
        self.assertEqual(activity["application_id"], "123")
        self.assertEqual(activity["details"], "Detail")
        self.assertEqual(activity["state"], "State")
        self.assertEqual(activity["assets"], {"large_image": "asset", "large_text": "Large",
                                               "small_image": "small", "small_text": "Small"})
        self.assertEqual(activity["buttons"], [{"label": "Open", "url": "https://example.com"}])
        self.assertEqual(activity["timestamps"]["start"], 940)
