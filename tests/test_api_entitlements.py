import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

# Isolate tests from any production configuration before importing the app.
os.environ["DB_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "lepost-tests-only-jwt-secret"
os.environ["TOKEN_ENC_SECRET"] = "lepost-tests-only-token-secret"

from fastapi import HTTPException

from app.auth import _ensure_not_suspended

from app.api import (
    QueryIn,
    TargetIn,
    _login_attempts,
    _blacklist_cache,
    check_rate_limit,
    record_failed_login,
    IPBlacklist,
    UserPatch,
    add_query,
    admin_patch_user,
    admin_monitoring_overview,
    admin_user_logs,
    get_activity,
    get_stats,
    list_accounts,
    validate_account,
)
from app.worker import _forget_worker, _mark_scheduler, _mark_worker, _scheduler_runtime, _worker_runtime_lock

from app.models import (
    Account,
    Base,
    Log,
    Query,
    SessionLocal,
    User,
    UserLicense,
    engine,
    utcnow,
)


class ApiEntitlementAndTenantTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def make_user(self, username, is_admin=False):
        user = User(username=username, password_hash="test-hash", is_admin=is_admin)
        self.db.add(user)
        self.db.flush()
        return user

    def make_account(self, owner):
        account = Account(
            owner_id=owner.id,
            label=f"{owner.username}-account",
            token_enc="test-encrypted-token",
        )
        self.db.add(account)
        self.db.flush()
        return account

    def test_bypass_creation_requires_server_side_entitlement(self):
        user = self.make_user("customer")
        account = self.make_account(user)
        second_account = self.make_account(user)
        self.db.add(UserLicense(
            user_id=user.id,
            expires_at=utcnow() + timedelta(days=30),
            allow_bypass=False,
        ))
        self.db.commit()

        request = QueryIn(
            query_type="bypass",
            bypass_data=[
                TargetIn(account_id=account.id, content="test"),
                TargetIn(account_id=second_account.id, content="test"),
            ],
            channel_id="123456789012345",
            channel_name="test-channel",
        )
        with self.assertRaises(HTTPException) as raised:
            add_query(request, user=user, db=self.db)
        self.assertEqual(raised.exception.status_code, 403)

    def test_bypass_creation_succeeds_when_entitled(self):
        user = self.make_user("entitled")
        account = self.make_account(user)
        second_account = self.make_account(user)
        self.db.add(UserLicense(
            user_id=user.id,
            expires_at=utcnow() + timedelta(days=30),
            allow_bypass=True,
            max_queries=5,
        ))
        self.db.commit()

        request = QueryIn(
            query_type="bypass",
            bypass_data=[
                TargetIn(account_id=account.id, content="test"),
                TargetIn(account_id=second_account.id, content="test"),
            ],
            channel_id="123456789012345",
            channel_name="test-channel",
        )
        result = add_query(request, user=user, db=self.db)
        self.assertIn("id", result)
        created = self.db.get(Query, result["id"])
        self.assertIsNotNone(created)
        self.assertEqual(created.query_type, "bypass")

    def test_dashboard_stats_require_entitlement(self):
        user = self.make_user("no-dashboard")
        self.db.add(UserLicense(
            user_id=user.id,
            expires_at=utcnow() + timedelta(days=30),
            allow_dashboard=False,
        ))
        self.db.commit()

        for endpoint in (get_stats, get_activity):
            with self.subTest(endpoint=endpoint.__name__):
                with self.assertRaises(HTTPException) as raised:
                    if endpoint is get_activity:
                        endpoint(days=7, user=user, db=self.db)
                    else:
                        endpoint(user=user, db=self.db)
                self.assertEqual(raised.exception.status_code, 403)



    def test_suspended_users_can_read_me_but_cannot_use_other_apis(self):
        user = self.make_user("suspended")
        user.is_suspended = True
        self.db.commit()

        _ensure_not_suspended(user, "/api/me")
        with self.assertRaises(HTTPException) as raised:
            _ensure_not_suspended(user, "/api/accounts")
        self.assertEqual(raised.exception.status_code, 403)

    def test_admin_cannot_create_perpetual_license_by_toggling_flags(self):
        user = self.make_user("unlicensed")
        self.db.commit()

        with self.assertRaises(HTTPException) as raised:
            admin_patch_user(
                uid=user.id,
                inp=UserPatch(allow_bypass=False, allow_dashboard=False),
                user=self.make_user("admin-license", is_admin=True),
                db=self.db,
            )
        self.assertEqual(raised.exception.status_code, 400)
        self.assertIsNone(
            self.db.query(UserLicense).filter_by(user_id=user.id).first()
        )

    def test_admin_can_assign_flags_when_adding_explicit_license_days(self):
        user = self.make_user("new-license")
        admin = self.make_user("admin-days", is_admin=True)
        self.db.commit()

        result = admin_patch_user(
            uid=user.id,
            inp=UserPatch(add_days=30, allow_bypass=True, allow_dashboard=True),
            user=admin,
            db=self.db,
        )
        self.assertTrue(result["ok"])
        license_row = self.db.query(UserLicense).filter_by(user_id=user.id).one()
        self.assertTrue(license_row.allow_bypass)
        self.assertTrue(license_row.allow_dashboard)
        self.assertGreater(license_row.expires_at, utcnow())


    def test_account_token_status_is_unknown_until_discord_api_validation(self):
        user = self.make_user("token-status")
        self.db.add(Account(
            owner_id=user.id,
            label="legacy-token",
            token_enc="legacy-plaintext-token",
        ))
        self.db.commit()

        rows = list_accounts(user=user, db=self.db)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["token_valid"])


    async def test_discord_rate_limit_keeps_token_validity_unknown(self):
        user = self.make_user("rate-limited-token")
        account = Account(
            owner_id=user.id,
            label="rate-limited",
            token_enc="legacy-plaintext-token",
        )
        self.db.add(account)
        self.db.commit()

        class FakeDiscord:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

            async def me(self):
                return {"error": 429, "message": "rate limited"}

        with patch("app.api.Discord", return_value=FakeDiscord()):
            result = await validate_account(account.id, user=user, db=self.db)

        self.assertIsNone(result["token_valid"])
        self.assertIn("429", result["error"])

    async def test_discord_unauthorized_response_marks_token_invalid(self):
        user = self.make_user("invalid-token")
        account = Account(
            owner_id=user.id,
            label="invalid",
            token_enc="legacy-plaintext-token",
        )
        self.db.add(account)
        self.db.commit()

        class FakeDiscord:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

            async def me(self):
                return {"error": 401, "message": "unauthorized"}

        with patch("app.api.Discord", return_value=FakeDiscord()):
            result = await validate_account(account.id, user=user, db=self.db)

        self.assertFalse(result["token_valid"])


    def test_repeated_login_lockouts_accumulate_and_persist_auto_ban(self):
        ip = "203.0.113.77"
        now = datetime.utcnow()
        _login_attempts[ip] = {
            "count": 5,
            "first_attempt": now - timedelta(hours=1),
            "locked_until": now - timedelta(seconds=1),
            "lockout_count": 2,
        }

        check_rate_limit(ip)
        self.assertEqual(_login_attempts[ip]["count"], 0)
        self.assertEqual(_login_attempts[ip]["lockout_count"], 2)

        for _ in range(5):
            record_failed_login(ip)

        self.assertIsNotNone(
            self.db.query(IPBlacklist).filter_by(ip=ip).first()
        )
        self.assertIn(ip, _blacklist_cache)
        _login_attempts.pop(ip, None)
        _blacklist_cache.discard(ip)


    def test_admin_monitoring_uses_live_database_and_runtime_heartbeats(self):
        customer = self.make_user("monitor-customer")
        admin = self.make_user("monitor-admin", is_admin=True)
        account = self.make_account(customer)
        query = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account.id}, "content": "monitor"}}]',
            channel_id="123456789012345",
            status="active",
        )
        self.db.add(query)
        self.db.flush()
        self.db.add(Log(query_id=query.id, level="SUCCESS", message="monitor success"))
        self.db.commit()

        _mark_worker(query.id, "running", clear_error=True)
        _mark_scheduler("running", clear_error=True)
        result = admin_monitoring_overview(user=admin, db=self.db)

        self.assertEqual(result["database"]["customers"], 1)
        self.assertEqual(result["database"]["accounts"], 1)
        self.assertEqual(result["database"]["queries_active"], 1)
        self.assertEqual(result["database"]["posts_success_24h"], 1)
        self.assertEqual(result["workers"]["running"], 1)
        self.assertEqual(result["scheduler"]["status"], "running")

        _mark_worker(query.id, "error", "test worker error")
        _mark_worker(query.id, "running")
        error_result = admin_monitoring_overview(user=admin, db=self.db)
        self.assertEqual(error_result["workers"]["errors"], 1)
        self.assertEqual(error_result["workers"]["items"][0]["status"], "error")

        _mark_worker(query.id, "running", clear_error=True)
        recovered = admin_monitoring_overview(user=admin, db=self.db)
        self.assertEqual(recovered["workers"]["running"], 1)
        self.assertEqual(recovered["workers"]["errors"], 0)

        with self.assertRaises(HTTPException) as raised:
            admin_monitoring_overview(user=customer, db=self.db)
        self.assertEqual(raised.exception.status_code, 403)

        _forget_worker(query.id)
        with _worker_runtime_lock:
            _scheduler_runtime.clear()

    def test_admin_user_logs_only_include_the_selected_customers_queries(self):
        customer_a = self.make_user("customer-a")
        customer_b = self.make_user("customer-b")
        admin = self.make_user("admin-user", is_admin=True)
        account_a = self.make_account(customer_a)
        account_b = self.make_account(customer_b)

        query_a = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account_a.id}, "content": "a"}}]',
            channel_id="123456789012345",
            status="stopped",
        )
        query_b = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account_b.id}, "content": "b"}}]',
            channel_id="123456789012345",
            status="stopped",
        )
        self.db.add_all([query_a, query_b])
        self.db.flush()
        self.db.add_all([
            Log(query_id=query_a.id, level="SUCCESS", message="customer A log"),
            Log(query_id=query_b.id, level="SUCCESS", message="customer B log"),
        ])
        self.db.commit()

        rows = admin_user_logs(
            uid=customer_a.id,
            limit=100,
            user=admin,
            db=self.db,
        )
        self.assertEqual([row["message"] for row in rows], ["customer A log"])


if __name__ == "__main__":
    unittest.main()
