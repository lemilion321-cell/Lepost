"""Isolated tests of the actual add-account handler and HTTP client, without live requests."""
import ast
import asyncio
import hashlib
import json
import logging
import secrets
import types
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import aiohttp
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]


def extracted(path, names, namespace):
    module = ast.parse((ROOT / path).read_text())
    nodes = []
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            node.decorator_list = []
            if not isinstance(node, ast.ClassDef):
                node.returns = None
                node.args.defaults = []
                for arg in node.args.args:
                    arg.annotation = None
            nodes.append(node)
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)


class AddAccountDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def scenario(self, status=200, cached=False, network=False, save_failure=False, diagnostic=True):
        sentinel = "FICTIONAL_SECRET_MUST_NOT_BE_LOGGED"
        secret_proxy = "http://private-user:private-password@proxy.invalid"
        logger = logging.getLogger("test.add_account_diagnostics")
        env = dict(asyncio=asyncio, hashlib=hashlib, json=json, logging=logging,
                   Optional=Optional, aiohttp=aiohttp, log=logger,
                   _denied_credentials={}, DISCORD_API="https://example.invalid")
        extracted("app/discord_client.py", {"_credential_id", "_denial_status", "_deny", "Discord"}, env)
        response = MagicMock(status=status)
        response.text = AsyncMock(return_value=json.dumps({"id": "12345", "username": "mock"}))
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=False)
        if network:
            context.__aenter__.side_effect = RuntimeError(sentinel + secret_proxy)
        session = MagicMock()
        session.request.return_value = context
        client = env["Discord"](sentinel, secret_proxy)
        async def enter(self):
            self.session = session
            return self
        async def leave(self, *args):
            pass
        env["Discord"].__aenter__ = enter
        env["Discord"].__aexit__ = leave
        if cached:
            env["_deny"](sentinel, 401)
        db = MagicMock()
        if save_failure:
            db.commit.side_effect = RuntimeError(sentinel)
        def account(**kwargs):
            return types.SimpleNamespace(id=1, **kwargs)
        def fail(result, what):
            raise HTTPException(400, what)
        endpoint = dict(Discord=lambda *args: client, Account=account, secrets=secrets,
                        log=logger, HTTPException=HTTPException, _require_active_license=lambda *args: None,
                        _enc_token=lambda raw: "mock-encrypted", utcnow=lambda: None, _discord_fail=fail)
        extracted("app/api.py", {"add_account"}, endpoint)
        with self.assertLogs(logger, level="INFO") as captured:
            if diagnostic:
                try:
                    result = await endpoint["add_account"](
                        types.SimpleNamespace(token=sentinel, proxy="", label="mock"),
                        types.SimpleNamespace(id=1, is_admin=True), db)
                    outcome = "saved"
                except HTTPException as exc:
                    outcome = exc.status_code
                except RuntimeError:
                    outcome = "save_failure"
            else:
                logger.info("unrelated-test-marker")
                client.session = session
                await client.me()
                outcome = "unrelated"
        logs = "\n".join(captured.output)
        self.assertNotIn(sentinel, logs)
        self.assertNotIn(secret_proxy, logs)
        self.assertNotIn("private-password", logs)
        expected_requests = 0 if cached else 1
        self.assertEqual(session.request.call_count, expected_requests)
        return outcome, logs, db

    async def test_success_keeps_single_request_and_commit(self):
        outcome, logs, db = await self.scenario()
        self.assertEqual(outcome, "saved")
        db.commit.assert_called_once()
        self.assertIn("source=upstream status=200", logs)
        self.assertIn("stage=complete", logs)

    async def test_upstream_401_is_distinct_and_not_saved(self):
        outcome, logs, db = await self.scenario(status=401)
        self.assertEqual(outcome, 400)
        self.assertIn("source=upstream status=401", logs)
        db.add.assert_not_called()

    async def test_cached_401_makes_no_request(self):
        outcome, logs, db = await self.scenario(cached=True)
        self.assertEqual(outcome, 400)
        self.assertIn("source=local_denial_cache", logs)
        self.assertNotIn("source=upstream", logs)
        db.add.assert_not_called()

    async def test_network_exception_redacts_details(self):
        outcome, logs, db = await self.scenario(network=True)
        self.assertEqual(outcome, 400)
        self.assertIn("source=client_exception exception_type=RuntimeError", logs)
        db.add.assert_not_called()

    async def test_save_failure_identifies_database_stage(self):
        outcome, logs, db = await self.scenario(save_failure=True)
        self.assertEqual(outcome, "save_failure")
        self.assertIn("stage=database_save event=failed", logs)

    async def test_other_operations_do_not_emit_add_account_events(self):
        outcome, logs, db = await self.scenario(diagnostic=False)
        self.assertNotIn("ADD_ACCOUNT", logs)


if __name__ == "__main__":
    unittest.main()
