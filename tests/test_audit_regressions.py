import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DB_URL", "sqlite://")
os.environ.setdefault("JWT_SECRET", "audit-tests-only")
from cryptography.fernet import Fernet
from fastapi import HTTPException
from app import api, token_storage, worker
from app.models import Account, Base, SessionLocal, User, engine


class TokenStorageTests(unittest.TestCase):
    def test_wrong_key_ciphertext_is_preserved_and_rejected_locally(self):
        stored = Fernet(Fernet.generate_key()).encrypt(b"fictional-token").decode()
        self.assertEqual(token_storage.encrypt_legacy_token(stored), stored)
        with self.assertRaises(ValueError):
            worker._dec_token(stored)
        with self.assertRaises(HTTPException) as error:
            api._dec_token(stored)
        self.assertEqual(error.exception.status_code, 409)

    def test_legacy_plaintext_is_migrated_once(self):
        original = "fictional-legacy-token"
        stored = token_storage.encrypt_legacy_token(original)
        self.assertEqual(token_storage.decrypt_token(stored), original)
        self.assertEqual(token_storage.encrypt_legacy_token(stored), stored)

    def test_current_ciphertext_round_trip(self):
        stored = api._enc_token("fictional-token")
        self.assertEqual(api._dec_token(stored), "fictional-token")
        self.assertEqual(worker._dec_token(stored), "fictional-token")


class AccountStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.owner = User(username="audit", password_hash="fixture", is_admin=True)
        self.db.add(self.owner)
        self.db.flush()
        self.account = Account(owner_id=self.owner.id, label="fixture",
                               token_enc=api._enc_token("fictional-token"),
                               token_valid=True, discord_status="online", keep_online=0)
        self.db.add(self.account)
        self.db.commit()
        self.discord = MagicMock()
        self.discord.__aenter__.return_value = self.discord
        self.discord.set_custom_status = AsyncMock()
        self.discord.me = AsyncMock()

    def tearDown(self):
        self.db.close()

    async def test_rejected_presence_preserves_settings(self):
        self.discord.set_custom_status.return_value = {"error": 401}
        with patch("app.api.Discord", return_value=self.discord):
            with self.assertRaises(HTTPException):
                await api.update_presence(self.account.id, api.PresenceIn(
                    discord_status="dnd", keep_online=1), self.owner, self.db)
        self.db.refresh(self.account)
        self.assertEqual(self.account.discord_status, "online")
        self.assertEqual(self.account.keep_online, 0)

    async def test_accepted_presence_persists_settings(self):
        self.discord.set_custom_status.return_value = {}
        with patch("app.api.Discord", return_value=self.discord), patch(
                "app.worker.stop_gateway", new_callable=AsyncMock):
            await api.update_presence(self.account.id, api.PresenceIn(
                discord_status="dnd"), self.owner, self.db)
        self.db.refresh(self.account)
        self.assertEqual(self.account.discord_status, "dnd")

    async def test_forbidden_is_unconfirmed_and_retains_credential(self):
        stored = self.account.token_enc
        self.discord.me.return_value = {"error": 403}
        with patch("app.api.Discord", return_value=self.discord):
            result = await api.validate_account(self.account.id, self.owner, self.db)
        self.assertIsNone(result["token_valid"])
        # A 403 is not fresh credential evidence; preserve the stored result/time.
        self.assertIs(self.account.token_valid, True)
        self.assertEqual(self.account.token_enc, stored)
        self.assertIsNone(self.account.token_checked_at)

    async def test_token_change_during_presence_does_not_commit_settings(self):
        async def replace_token(*args):
            self.account.token_enc = api._enc_token("fictional-replacement")
            self.db.commit()
            return {}
        self.discord.set_custom_status.side_effect = replace_token
        with patch("app.api.Discord", return_value=self.discord):
            with self.assertRaises(HTTPException) as error:
                await api.update_presence(self.account.id, api.PresenceIn(
                    discord_status="dnd", keep_online=1), self.owner, self.db)
        self.assertEqual(error.exception.status_code, 409)
        self.db.refresh(self.account)
        self.assertEqual(self.account.discord_status, "online")

    async def test_background_profile_discards_response_after_token_change(self):
        from app.main import backfill_account_profiles
        async def replace_token():
            self.account.token_enc = api._enc_token("fictional-replacement")
            self.db.commit()
            return {"id": "old-profile", "username": "old-name"}
        self.discord.me.side_effect = replace_token
        with patch("app.discord_client.Discord", return_value=self.discord):
            await backfill_account_profiles()
        self.db.refresh(self.account)
        self.assertFalse(self.account.dc_id)

    async def test_unauthorized_still_marks_invalid(self):
        self.discord.me.return_value = {"error": 401}
        with patch("app.api.Discord", return_value=self.discord):
            result = await api.validate_account(self.account.id, self.owner, self.db)
        self.assertFalse(result["token_valid"])


if __name__ == "__main__":
    unittest.main()
