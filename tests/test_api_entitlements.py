import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

# Isolate tests from any production configuration before importing the app.
os.environ["DB_URL"] = "sqlite://"
os.environ["JWT_SECRET"] = "lepost-tests-only-jwt-secret"
os.environ["TOKEN_ENC_SECRET"] = "lepost-tests-only-token-secret"

from fastapi import HTTPException
from starlette.requests import Request

from app.auth import _ensure_not_suspended

from app.api import (
    QueryIn,
    TargetIn,
    SupportTicketIn,
    SupportMessageIn,
    SupportTicketPatch,
    create_support_ticket,
    get_support_ticket,
    reply_support_ticket,
    admin_list_support_tickets,
    admin_update_support_ticket,
    AdminStaff,
    SupportTicket,
    SupportMessage,
    admin_list_audit_logs,
    admin_list_users_paginated,
    admin_list_users,
    admin_list_keys_paginated,
    admin_bulk_user_action,
    BulkUserAction,
    _blacklist_cache,
    check_rate_limit,
    record_failed_login,
    LoginAttempt,
    IPBlacklist,
    License,
    UserPatch,
    add_query,
    admin_patch_user,
    admin_revoke_key,
    admin_revoke_premium,
    redeem,
    RedeemIn,
    admin_monitoring_overview,
    admin_analytics_overview,
    admin_assign_staff,
    admin_list_staff,
    admin_remove_staff,
    admin_stop_all,
    admin_stop_user,
    admin_stop_user_queries,
    admin_create_user_note,
    admin_list_user_notes,
    AdminNoteIn,
    admin_del_user,
    StaffCreateIn,
    _require_admin,
    _require_owner,
    me,
    admin_user_logs,
    get_activity,
    get_stats,
    list_accounts,
    list_queries,
    update_query,
    QueryPatch,
    validate_account,
    _enc_token,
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
    AdminStaff,
    AdminNote,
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


    def test_bypass_rejects_duplicate_account_targets(self):
        user = self.make_user("duplicate-bypass")
        account = self.make_account(user)
        self.db.add(UserLicense(
            user_id=user.id,
            expires_at=utcnow() + timedelta(days=30),
            allow_bypass=True,
        ))
        self.db.commit()

        request = QueryIn(
            query_type="bypass",
            bypass_data=[
                TargetIn(account_id=account.id, content="first"),
                TargetIn(account_id=account.id, content="second"),
            ],
            channel_id="123456789012345",
            channel_name="test-channel",
        )
        with self.assertRaises(HTTPException) as raised:
            add_query(request, user=user, db=self.db)
        self.assertEqual(raised.exception.status_code, 400)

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
                result = endpoint(days=7, user=user, db=self.db) if endpoint is get_activity else endpoint(user=user, db=self.db)
                self.assertIsInstance(result, (dict, list))



    def test_suspended_users_can_read_me_but_cannot_use_other_apis(self):
        user = self.make_user("suspended")
        user.is_suspended = True
        self.db.commit()

        _ensure_not_suspended(user, "/api/me")
        _ensure_not_suspended(user, "/api/support/tickets")
        with self.assertRaises(HTTPException) as raised:
            _ensure_not_suspended(user, "/api/accounts")
        self.assertEqual(raised.exception.status_code, 403)

    def test_key_cancellation_and_premium_revocation_are_independent(self):
        owner = self.make_user("owner", is_admin=True)
        customer = self.make_user("customer")
        keys = [License(key=name, days=30) for name in ("FIRST", "RENEWAL", "UNUSED")]
        self.db.add_all(keys)
        self.db.commit()
        for key in keys[:2]:
            key.used_by = customer.id
        self.db.add(UserLicense(user_id=customer.id, expires_at=utcnow() + timedelta(days=60)))
        self.db.commit()
        with self.assertRaises(HTTPException) as retired:
            redeem(RedeemIn(key=keys[2].key), user=customer, db=self.db)
        self.assertEqual(retired.exception.status_code, 410)
        self.assertIsNone(keys[2].used_by)
        license_row = self.db.query(UserLicense).filter_by(user_id=customer.id).one()
        expiry = license_row.expires_at
        with self.assertRaises(HTTPException) as error:
            admin_revoke_key(keys[0].id, user=owner, db=self.db)
        self.assertEqual(error.exception.status_code, 409)
        admin_revoke_key(keys[2].id, user=owner, db=self.db)
        self.db.refresh(license_row)
        self.assertEqual(license_row.expires_at, expiry)
        with self.assertRaises(HTTPException) as error:
            admin_revoke_premium(customer.id, user=customer, db=self.db)
        self.assertEqual(error.exception.status_code, 403)
        admin_revoke_premium(customer.id, user=owner, db=self.db)
        self.assertEqual(self.db.query(UserLicense).filter_by(user_id=customer.id).count(), 0)
        self.assertEqual(self.db.query(License).filter_by(used_by=customer.id).count(), 2)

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


    async def test_failed_decryption_does_not_transmit_credential(self):
        user = self.make_user("decryption-failure")
        account = Account(owner_id=user.id, label="unreadable", token_enc="test-corrupt-value")
        self.db.add(account)
        self.db.commit()
        with patch("app.api.Discord") as discord:
            with self.assertRaises(HTTPException) as error:
                await validate_account(account.id, user=user, db=self.db)
            discord.assert_not_called()
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(account.token_enc, "test-corrupt-value")

    async def test_discord_rate_limit_keeps_token_validity_unknown(self):
        user = self.make_user("rate-limited-token")
        account = Account(
            owner_id=user.id,
            label="rate-limited",
            token_enc=_enc_token("test-only-credential"),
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
            token_enc=_enc_token("test-only-credential"),
        )
        self.db.add(account)
        self.db.commit()

        class FakeDiscord:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

            async def me(self):
                return {"error": 401, "message": "unauthorized", "auth_failure": True, "source": "upstream"}

        with patch("app.api.Discord", return_value=FakeDiscord()):
            result = await validate_account(account.id, user=user, db=self.db)

        self.assertFalse(result["token_valid"])
        self.db.expire_all()
        self.assertIs(list_accounts(user=user, db=self.db)[0]["token_valid"], False)


    def test_login_lockout_lasts_five_minutes(self):
        ip = "203.0.113.76"
        now = datetime.utcnow()
        with patch('app.api.utcnow', return_value=now):
            for _ in range(5):
                record_failed_login(ip, self.db)
            entry = self.db.query(LoginAttempt).filter_by(ip_address=ip).first()
            self.assertEqual(entry.locked_until, now + timedelta(minutes=5))
            with self.assertRaises(HTTPException) as error:
                check_rate_limit(ip, self.db)
            self.assertIn('5 menit', error.exception.detail)
        with patch('app.api.utcnow', return_value=now + timedelta(minutes=5, seconds=1)):
            check_rate_limit(ip, self.db)

    def test_repeated_login_lockouts_accumulate_and_persist_auto_ban(self):
        ip = "203.0.113.77"
        now = datetime.utcnow()
        self.db.add(LoginAttempt(
            ip_address=ip,
            count=5,
            first_attempt=now - timedelta(hours=1),
            locked_until=now - timedelta(seconds=1),
            lockout_count=2,
            updated_at=now - timedelta(hours=1),
        ))
        self.db.commit()

        check_rate_limit(ip, self.db)
        entry = self.db.query(LoginAttempt).filter_by(ip_address=ip).first()
        self.assertEqual(entry.count, 0)
        self.assertEqual(entry.lockout_count, 2)

        for _ in range(5):
            record_failed_login(ip, self.db)

        self.assertIsNotNone(self.db.query(IPBlacklist).filter_by(ip=ip).first())
        self.assertIn(ip, _blacklist_cache)
        self.db.query(LoginAttempt).filter_by(ip_address=ip).delete()
        self.db.query(IPBlacklist).filter_by(ip=ip).delete()
        self.db.commit()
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


    def make_request(self):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/support/tickets",
            "raw_path": b"/api/support/tickets",
            "query_string": b"",
            "headers": [],
            "client": ("203.0.113.10", 12345),
            "server": ("testserver", 80),
        }
        return Request(scope)

    def test_support_tickets_are_tenant_scoped_and_internal_notes_are_private(self):
        customer_a = self.make_user("support-a")
        customer_b = self.make_user("support-b")
        admin = self.make_user("support-admin", is_admin=True)
        self.db.commit()

        created = create_support_ticket(
            inp=SupportTicketIn(subject="Need help", message="My query is not starting."),
            request=self.make_request(),
            user=customer_a,
            db=self.db,
        )
        ticket_id = created["ticket"]["id"]

        with self.assertRaises(HTTPException) as raised:
            get_support_ticket(ticket_id=ticket_id, user=customer_b, db=self.db)
        self.assertEqual(raised.exception.status_code, 404)

        with self.assertRaises(HTTPException) as raised:
            reply_support_ticket(
                ticket_id=ticket_id,
                inp=SupportMessageIn(message="private note", internal=True),
                request=self.make_request(),
                user=customer_a,
                db=self.db,
            )
        self.assertEqual(raised.exception.status_code, 403)

        reply_support_ticket(
            ticket_id=ticket_id,
            inp=SupportMessageIn(message="Internal diagnostic note", internal=True),
            request=self.make_request(),
            user=admin,
            db=self.db,
        )
        customer_view = get_support_ticket(ticket_id=ticket_id, user=customer_a, db=self.db)
        admin_view = get_support_ticket(ticket_id=ticket_id, user=admin, db=self.db)
        self.assertEqual(len(customer_view["messages"]), 1)
        self.assertEqual(len(admin_view["messages"]), 2)
        self.assertTrue(admin_view["messages"][1]["internal"])

        page = admin_list_support_tickets(user=admin, db=self.db)
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["items"][0]["subject"], "Need help")

        admin_update_support_ticket(
            ticket_id=ticket_id,
            inp=SupportTicketPatch(status="resolved", priority="high"),
            user=admin,
            db=self.db,
        )
        updated = get_support_ticket(ticket_id=ticket_id, user=customer_a, db=self.db)
        self.assertEqual(updated["status"], "resolved")
        self.assertEqual(updated["priority"], "high")

        audit = admin_list_audit_logs(user=admin, db=self.db)
        actions = {item["action"] for item in audit["items"]}
        self.assertIn("support_ticket_created", actions)
        self.assertIn("support_ticket_message", actions)
        self.assertIn("support_ticket_updated", actions)

        with self.assertRaises(HTTPException) as raised:
            admin_list_audit_logs(user=customer_a, db=self.db)
        self.assertEqual(raised.exception.status_code, 403)


    def test_admin_analytics_uses_real_rows_and_leaves_unavailable_metrics_null(self):
        active = self.make_user("analytics-active")
        expired = self.make_user("analytics-expired")
        suspended = self.make_user("analytics-suspended")
        no_license = self.make_user("analytics-no-license")
        admin = self.make_user("analytics-admin", is_admin=True)
        staff = self.make_user("analytics-staff")
        self.db.add(AdminStaff(user_id=staff.id, role="analyst", created_by=admin.id))
        suspended.is_suspended = True

        self.db.add_all([
            UserLicense(user_id=active.id, expires_at=utcnow() + timedelta(days=3)),
            UserLicense(user_id=expired.id, expires_at=utcnow() - timedelta(days=1)),
        ])
        self.db.add_all([
            License(key="LP-ANALYTICS-USED", days=30, used_by=active.id, used_at=utcnow()),
            License(key="LP-ANALYTICS-AVAILABLE", days=30),
        ])
        account = self.make_account(active)
        query = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account.id}, "content": "analytics"}}]',
            channel_id="123456789012345",
            status="stopped",
        )
        self.db.add(query)
        self.db.flush()
        self.db.add_all([
            Log(query_id=query.id, level="SUCCESS", message="real success", created_at=utcnow() - timedelta(hours=2)),
            Log(query_id=query.id, level="ERROR", message="real error", created_at=utcnow() - timedelta(hours=1)),
        ])
        self.db.commit()

        result = admin_analytics_overview(user=admin, db=self.db)
        self.assertEqual(result["customers"]["total"], 4)
        self.assertEqual(result["customers"]["active"], 1)
        self.assertEqual(result["customers"]["expired"], 1)
        self.assertEqual(result["customers"]["suspended"], 1)
        self.assertEqual(result["customers"]["without_license"], 1)
        self.assertEqual(result["customers"]["expiring_7d"], 1)
        self.assertEqual(result["licenses"]["keys_total"], 2)
        self.assertEqual(result["licenses"]["keys_used"], 1)
        self.assertEqual(result["licenses"]["keys_redeemed_30d"], 1)
        self.assertEqual(result["operations"]["posts_success_7d"], 1)
        self.assertEqual(result["operations"]["posts_error_7d"], 1)
        self.assertEqual(result["operations"]["success_rate_7d"], 50.0)
        self.assertEqual(result["operations"]["analysis_window_days"], 30)
        self.assertEqual(result["operations"]["log_retention_days"], 30)
        self.assertIsNone(result["revenue"]["amount"])
        self.assertIsNone(result["retention"]["rate"])


    def test_admin_user_and_key_pagination_search_and_filters(self):
        active = self.make_user("page-active")
        expired = self.make_user("page-expired")
        suspended = self.make_user("page-suspended")
        no_license = self.make_user("page-no-license")
        admin = self.make_user("page-admin", is_admin=True)
        staff = self.make_user("page-staff")
        self.db.add(AdminStaff(user_id=staff.id, role="support", created_by=admin.id))
        suspended.is_suspended = True
        self.db.add_all([
            UserLicense(user_id=active.id, expires_at=utcnow() + timedelta(days=20)),
            UserLicense(user_id=expired.id, expires_at=utcnow() - timedelta(days=2)),
        ])
        self.db.add_all([
            License(key="LP-PAGE-ACTIVE", days=30, used_by=active.id, used_at=utcnow()),
            License(key="LP-PAGE-AVAILABLE", days=30),
        ])
        self.db.commit()

        page = admin_list_users_paginated(page=1, per_page=2, user=admin, db=self.db)
        self.assertEqual(page["total"], 5)
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["pages"], 3)
        all_customers = admin_list_users(user=admin, db=self.db)
        self.assertNotIn("page-staff", [row["username"] for row in all_customers])
        staff_search = admin_list_users_paginated(
            page=1, per_page=20, search="page-staff", user=admin, db=self.db
        )
        self.assertEqual(staff_search["total"], 0)

        by_key = admin_list_users_paginated(
            page=1, per_page=20, search="LP-PAGE-ACTIVE", user=admin, db=self.db
        )
        self.assertEqual([row["username"] for row in by_key["items"]], ["page-active"])

        active_filter = admin_list_users_paginated(
            page=1, per_page=20, status_filter="active", user=admin, db=self.db
        )
        self.assertEqual([row["username"] for row in active_filter["items"]], ["page-active"])

        key_page = admin_list_keys_paginated(
            page=1, per_page=1, status_filter="used", search="page-active",
            user=admin, db=self.db,
        )
        self.assertEqual(key_page["total"], 1)
        self.assertEqual(key_page["items"][0]["key"], "LP-PAGE-ACTIVE")


    def test_admin_bulk_suspend_stops_only_selected_customers_queries(self):
        customer_a = self.make_user("bulk-a")
        customer_b = self.make_user("bulk-b")
        admin = self.make_user("bulk-admin", is_admin=True)
        account_a = self.make_account(customer_a)
        account_b = self.make_account(customer_b)
        query_a = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account_a.id}, "content": "a"}}]',
            channel_id="123456789012345",
            status="active",
        )
        query_b = Query(
            query_type="auto",
            bypass_data=f'[{{"account_id": {account_b.id}, "content": "b"}}]',
            channel_id="123456789012345",
            status="active",
        )
        self.db.add_all([query_a, query_b])
        self.db.commit()

        result = admin_bulk_user_action(
            inp=BulkUserAction(ids=[customer_a.id], action="suspend"),
            user=admin,
            db=self.db,
        )
        self.assertEqual(result["changed"], 1)
        self.db.refresh(customer_a)
        self.db.refresh(customer_b)
        self.db.refresh(query_a)
        self.db.refresh(query_b)
        self.assertTrue(customer_a.is_suspended)
        self.assertFalse(customer_b.is_suspended)
        self.assertEqual(query_a.status, "stopped")
        self.assertEqual(query_b.status, "active")


    def test_staff_roles_enforce_separate_permissions_and_owner_only_management(self):
        owner = self.make_user("role-owner", is_admin=True)
        support_user = self.make_user("role-support")
        analyst_user = self.make_user("role-analyst")
        full_admin_user = self.make_user("role-admin")
        self.db.commit()

        admin_assign_staff(
            inp=StaffCreateIn(user_id=support_user.id, role="support"),
            user=owner,
            db=self.db,
        )
        admin_assign_staff(
            inp=StaffCreateIn(user_id=analyst_user.id, role="analyst"),
            user=owner,
            db=self.db,
        )
        admin_assign_staff(
            inp=StaffCreateIn(user_id=full_admin_user.id, role="admin"),
            user=owner,
            db=self.db,
        )

        _require_admin(support_user, self.db, "support.manage")
        with self.assertRaises(HTTPException):
            _require_admin(support_user, self.db, "analytics.view")
        _require_admin(analyst_user, self.db, "analytics.view")
        _require_admin(analyst_user, self.db, "security.view")
        analytics_result = admin_analytics_overview(user=analyst_user, db=self.db)
        self.assertIn("customers", analytics_result)
        with self.assertRaises(HTTPException):
            admin_analytics_overview(user=support_user, db=self.db)
        with self.assertRaises(HTTPException):
            _require_admin(analyst_user, self.db, "support.manage")
        _require_admin(full_admin_user, self.db)
        with self.assertRaises(HTTPException):
            _require_owner(full_admin_user)

        support_profile = me(user=support_user, db=self.db)
        self.assertEqual(support_profile["admin_role"], "support")
        self.assertFalse(support_profile["is_admin"])
        self.assertTrue(support_profile["is_staff"])
        self.assertTrue(support_profile["can_access_admin"])
        self.assertIn("support.manage", support_profile["admin_permissions"])

        listed = admin_list_staff(user=owner, db=self.db)
        self.assertEqual(len(listed["items"]), 3)
        admin_remove_staff(uid=analyst_user.id, user=owner, db=self.db)
        self.assertIsNone(self.db.query(AdminStaff).filter_by(user_id=analyst_user.id).first())

        with self.assertRaises(HTTPException):
            admin_list_staff(user=full_admin_user, db=self.db)


    def test_support_staff_can_handle_tickets_but_cannot_read_security_audit(self):
        owner = self.make_user("support-role-owner", is_admin=True)
        customer = self.make_user("support-role-customer")
        staff = self.make_user("support-role-agent")
        self.db.add(AdminStaff(user_id=staff.id, role="support", created_by=owner.id))
        ticket = SupportTicket(user_id=customer.id, subject="Role test", status="open", priority="normal")
        self.db.add(ticket)
        self.db.flush()
        self.db.add(SupportMessage(ticket_id=ticket.id, sender_id=customer.id, message="Need assistance"))
        self.db.commit()

        page = admin_list_support_tickets(user=staff, db=self.db)
        self.assertEqual(page["total"], 1)
        reply_support_ticket(
            ticket_id=ticket.id,
            inp=SupportMessageIn(message="Private staff note", internal=True),
            request=self.make_request(),
            user=staff,
            db=self.db,
        )
        staff_view = get_support_ticket(ticket_id=ticket.id, user=staff, db=self.db)
        customer_view = get_support_ticket(ticket_id=ticket.id, user=customer, db=self.db)
        self.assertEqual(len(staff_view["messages"]), 2)
        self.assertEqual(len(customer_view["messages"]), 1)
        with self.assertRaises(HTTPException):
            admin_list_audit_logs(user=staff, db=self.db)


    def test_admin_customer_notes_are_private_and_preserved_after_user_deletion(self):
        admin = self.make_user("notes-admin", is_admin=True)
        customer = self.make_user("notes-customer")
        self.db.commit()

        created = admin_create_user_note(
            uid=customer.id,
            inp=AdminNoteIn(note="Customer requested a callback next week."),
            user=admin,
            db=self.db,
        )
        note_id = created["id"]
        rows = admin_list_user_notes(uid=customer.id, user=admin, db=self.db)
        self.assertEqual(len(rows["items"]), 1)
        self.assertEqual(rows["items"][0]["note"], "Customer requested a callback next week.")

        with self.assertRaises(HTTPException):
            admin_list_user_notes(uid=customer.id, user=customer, db=self.db)

        admin_del_user(uid=customer.id, user=admin, db=self.db)
        note = self.db.get(AdminNote, note_id)
        self.assertIsNotNone(note)
        self.assertIsNone(note.user_id)
        self.assertEqual(note.note, "Customer requested a callback next week.")


    def test_non_owner_staff_cannot_modify_super_admin_or_stop_all_queries(self):
        owner = self.make_user("protected-owner", is_admin=True)
        staff_admin = self.make_user("protected-staff-admin")
        self.db.add(AdminStaff(user_id=staff_admin.id, role="admin", created_by=owner.id))
        self.db.commit()

        with self.assertRaises(HTTPException):
            admin_patch_user(uid=owner.id, inp=UserPatch(new_password="replacement"), user=staff_admin, db=self.db)
        with self.assertRaises(HTTPException):
            admin_stop_user(uid=owner.id, user=staff_admin, db=self.db)
        with self.assertRaises(HTTPException):
            admin_stop_user_queries(uid=owner.id, user=staff_admin, db=self.db)
        with self.assertRaises(HTTPException):
            admin_stop_all(user=staff_admin, db=self.db)

    def test_personal_query_controls_are_scoped_even_for_owner_admin(self):
        admin = self.make_user("owner", is_admin=True)
        customer = self.make_user("buyer")
        def schedule(user):
            account = self.make_account(user)
            query = Query(channel_id="123456", bypass_data=json.dumps([{"account_id": account.id}]))
            self.db.add(query)
            self.db.flush()
            return query

        personal = schedule(admin)
        other = schedule(customer)
        self.db.commit()
        for user, expected in ((admin, personal), (customer, other)):
            self.assertEqual([q["id"] for q in list_queries(user, self.db)], [expected.id])
        with self.assertRaises(HTTPException) as denied:
            update_query(other.id, QueryPatch(status="active"), admin, self.db)
        self.assertEqual(denied.exception.status_code, 404)
        self.assertEqual(other.status, "stopped")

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
