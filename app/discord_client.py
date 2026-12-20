import asyncio
import hashlib
import random
import re
import json
import logging
import secrets
import time
from time import monotonic
from typing import Optional
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp_socks import ProxyConnector

from config import DISCORD_API
from app.token_diagnostics import trace_token, trace_http

log = logging.getLogger("autopost.discord")

# Suppress repeated unauthorized requests briefly without persisting stale results.
DENIAL_TTL_SECONDS = 60.0
_denied_credentials = {}
_gateway_terminal = {}


def _credential_id(token):
    return hashlib.sha256(token.encode()).digest()


def _denial_status(token):
    key = _credential_id(token)
    entry = _denied_credentials.get(key)
    if entry is None:
        return None
    status, expires_at = entry
    if monotonic() >= expires_at:
        _denied_credentials.pop(key, None)
        return None
    return status


def _deny(token, status):
    # Forbidden access belongs to the request, not to the whole credential.
    if status == 401:
        _denied_credentials[_credential_id(token)] = (status, monotonic() + DENIAL_TTL_SECONDS)


def is_credential_rejection(result):
    """Only a classified Discord API response is fresh credential evidence."""
    return (isinstance(result, dict) and result.get('error') == 401
            and result.get('auth_failure') is True
            and result.get('source') == 'upstream')


def is_access_blocked(result):
    return isinstance(result, dict) and (
        result.get('error') in (403, 'BLOCKED_BY_CLOUDFLARE', 'AUTH_UNCONFIRMED', 'IDENTITY_UNCONFIRMED')
        or (result.get('error') == 401 and not is_credential_rejection(result))
    )


def _classify_http_error(status, headers, text, response_url):
    """Classify received evidence without logging bodies or issuing requests."""
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None
    sample = text[:65536].lower()
    server = str(headers.get('Server', '')).lower()
    challenge = str(headers.get('cf-mitigated', '')).lower() == 'challenge'
    content_type = str(headers.get('Content-Type', '')).lower()
    html = 'text/html' in content_type or sample.lstrip().startswith('<')
    code = payload.get('code') if isinstance(payload, dict) else None
    edge_code = 1010 if (code == 1010 or (
        not isinstance(payload, dict) and re.search(r'\b1010\b', sample)
    )) else None
    branded = ('cloudflare' in server or 'cloudflare' in sample
               or (bool(headers.get('CF-Ray')) and edge_code == 1010))
    if (challenge or code == 1010 or (branded and edge_code == 1010)
            or (status >= 400 and branded and html)):
        return {'error': 'BLOCKED_BY_CLOUDFLARE', 'http_status': status,
                'cloudflare_code': edge_code, 'source': 'edge', 'auth_failure': False,
                'message': 'Rute diblokir Cloudflare; validitas token belum diketahui.'}
    expected = urlsplit(DISCORD_API)
    actual = urlsplit(str(response_url or ''))
    api_response = (
        actual.scheme == expected.scheme == 'https'
        and actual.netloc == expected.netloc
        and actual.path.startswith(expected.path.rstrip('/') + '/')
        and 'application/json' in content_type
        and isinstance(payload, dict) and isinstance(payload.get('message'), str)
        and type(code) is int
    )
    if status >= 400 and api_response and (status == 401 or code in (40001, 50014)):
        return {'error': 401, 'http_status': status, 'discord_code': code,
                'source': 'upstream', 'auth_failure': True,
                'message': 'Autentikasi ditolak oleh API Discord.'}
    if status == 401:
        return {'error': 'AUTH_UNCONFIRMED', 'http_status': status,
                'source': 'upstream_unconfirmed', 'auth_failure': False,
                'message': 'Respons 401 belum terkonfirmasi sebagai penolakan API Discord.'}
    if status == 403:
        return {'error': 403, 'http_status': status, 'source': 'upstream',
                'auth_failure': False, 'message': 'Akses endpoint ditolak; token tidak ditandai invalid.'}
    return None


def _diagnostic(event, **fields):
    # Callers pass only fixed event names, numeric statuses and opaque trace IDs.
    log.info("LEPOST_DIAG %s", json.dumps({"event": event, **fields}, sort_keys=True))


def _safe_endpoint(path):
    patterns = (
        (r"/users/@me", "/users/@me"),
        (r"/users/@me/settings", "/users/@me/settings"),
        (r"/users/@me/guilds", "/users/@me/guilds"),
        (r"/gateway", "/gateway"),
        (r"/guilds/[0-9]+/channels", "/guilds/{id}/channels"),
        (r"/channels/[0-9]+", "/channels/{id}"),
        (r"/channels/[0-9]+/typing", "/channels/{id}/typing"),
        (r"/channels/[0-9]+/messages", "/channels/{id}/messages"),
    )
    for pattern, label in patterns:
        if re.fullmatch(pattern, path):
            return label
    return "/other"


MAX_RETRY_429 = 3
RETRY_INLINE_MAX = 60.0     # FIX-429
RETRY_AFTER_CAP = 21600.0   # FIX-429: slowmode maks 6 jam

_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-A536E) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    "X-Super-Properties": "eyJvcyI6IkFuZHJvaWQiLCJicm93c2VyIjoiQ2hyb21lIiwiZGV2aWNlIjoiIiwic3lzdGVtX2xvY2FsZSI6ImlkLUlEIiwiYnJvd3Nlcl91c2VyX2FnZW50IjoiTW96aWxsYS81LjAgKExpbnV4OyBBbmRyb2lkIDEzOyBTTS1HOTkxQikgQXBwbGVXZWJLaXQvNTM3LjM2IChLSFRNTCwgbGlrZSBHZWNrbykgQ2hyb21lLzEyMC4wLjAuMCBNb2JpbGUgU2FmYXJpLzUzNy4zNiIsImJyb3dzZXJfdmVyc2lvbiI6IjEyMC4wLjAuMCIsIm9zX3ZlcnNpb24iOiIxMyIsInJlZmVycmVyIjoiIiwicmVmZXJyaW5nX2RvbWFpbiI6IiIsInJlZmVycmVyX2N1cnJlbnQiOiIiLCJyZWZlcnJpbmdfZG9tYWluX2N1cnJlbnQiOiIiLCJyZWxlYXNlX2NoYW5uZWwiOiJzdGFibGUiLCJjbGllbnRfYnVpbGRfbnVtYmVyIjoyNDAwMDAsImNsaWVudF9ldmVudF9zb3VyY2UiOm51bGx9",
    "X-Discord-Locale": "id-ID",
    "Origin": "https://discord.com",
    "Referer": "https://discord.com/channels/@me",
}


def _color_to_int(value, default: int = 0x8B5CF6) -> int:
    try:
        s = str(value or "").strip().lstrip("#")
        return int(s, 16) if s else default
    except (TypeError, ValueError):
        return default


class Discord:
    def __init__(self, token: str, proxy: str = ""):
        self.token = (token or "").strip()
        self.proxy = (proxy or "").strip()
        self.session: Optional[aiohttp.ClientSession] = None
        self.trace_id = secrets.token_hex(8)
        self.last_response_source = None
        self.last_http_status = None
        self.trace_origin = 'unspecified'
        self.trace_account_id = None

    async def __aenter__(self):
        # TOKEN_SETTLE: beri jeda singkat supaya tidak request di milidetik yang sama dengan simpan token
        await asyncio.sleep(0.5)
        connector = ProxyConnector.from_url(self.proxy) if self.proxy else None
        self.session = aiohttp.ClientSession(
            connector=connector,
            headers={**_HEADERS, "Authorization": self.token},
            timeout=aiohttp.ClientTimeout(total=20),
        )
        return self

    async def __aexit__(self, *a):
        if self.session:
            await self.session.close()

    async def _req(self, method: str, path: str, _retry: int = 0, **kw):
        """Return JSON Discord kalau sukses, atau {"error": status, "message": str}."""
        request_id = secrets.token_hex(6)
        diagnostic_started = time.monotonic()
        trace_args = dict(origin=self.trace_origin, account_id=self.trace_account_id,
                          request_id=request_id, path=path)
        def http_log(event, source, status=None):
            trace_http(self.token, event, source=source, status=status,
                       method=method, path=path, request_id=request_id,
                       origin=self.trace_origin, account_id=self.trace_account_id,
                       proxy_used=bool(self.proxy), attempt=_retry,
                       started_at=diagnostic_started)

        track_response = path in {'/users/@me', '/users/@me/settings'}
        denied = _denial_status(self.token)
        if denied == 401:
            http_log("denied", "cache", 401)
            trace_token(self.token, 'response', source='cache', status=401, **trace_args)
            self.last_response_source = "identity_denial_cache"
            self.last_http_status = 401
            _diagnostic("http_result", trace_id=self.trace_id, method=method,
                        endpoint=_safe_endpoint(path), source=self.last_response_source,
                        http_status=401, transport="proxy" if self.proxy else "direct")
            return {"error": 401, "http_status": 401, "source": "cache",
                    "auth_failure": False, "message": "Autentikasi identitas sebelumnya ditolak."}
        if track_response:
            trace_token(self.token, 'begin', **trace_args)
        http_log("begin", "upstream")
        try:
            async with self.session.request(method, DISCORD_API + path, **kw) as r:
                txt = await r.text()
                classified = _classify_http_error(r.status, r.headers, txt, r.url)
                http_log("response", "upstream", r.status)
                if track_response or r.status in (401, 403):
                    trace_source = 'network' if classified and classified.get('source') in ('edge', 'upstream_unconfirmed') else 'discord'
                    trace_token(self.token, 'response', source=trace_source, status=r.status, **trace_args)
                self.last_response_source = classified['source'] if classified else "upstream"
                self.last_http_status = r.status
                _diagnostic("http_result", trace_id=self.trace_id, method=method,
                            endpoint=_safe_endpoint(path), source=self.last_response_source, http_status=r.status,
                            transport="proxy" if self.proxy else "direct")
                if classified is not None:
                    if is_credential_rejection(classified) and method == "GET" and path == "/users/@me":
                        _deny(self.token, 401)
                    _diagnostic('http_classification', trace_id=self.trace_id,
                                http_status=r.status, source=classified['source'],
                                auth_failure=classified['auth_failure'],
                                discord_code=classified.get('discord_code'),
                                cloudflare_code=classified.get('cloudflare_code'))
                    return classified

                if r.status == 429:
                    wait = 5.0
                    try:
                        wait = float(json.loads(txt).get("retry_after", r.headers.get("Retry-After", 5)))
                    except Exception:
                        try:
                            wait = float(r.headers.get("Retry-After", 5))
                        except (TypeError, ValueError):
                            pass
                    wait = min(max(wait, 1.0), RETRY_AFTER_CAP)
                    if wait <= RETRY_INLINE_MAX and _retry < MAX_RETRY_429:
                        await asyncio.sleep(wait + 0.5)
                        return await self._req(method, path, _retry + 1, **kw)
                    # Habis retry — kembalikan error dengan retry_after supaya worker bisa sleep
                    log.warning("Discord API rate limited")
                    return {"error": 429, "message": "Rate limited", "retry_after": wait}

                if r.status >= 400:
                    log.warning("Discord API request failed: status %s", r.status)
                    return {"error": r.status, "message": "Request Discord gagal."}

                payload = json.loads(txt) if txt else {}
                if isinstance(payload, dict):
                    # Only our error classifier can attach authentication evidence.
                    payload.pop('auth_failure', None)
                return payload
        except asyncio.CancelledError:
            http_log("cancelled", "client")
            raise
        except Exception as e:  # network / proxy / timeout / json
            http_log("exception", "client")
            if track_response:
                trace_token(self.token, 'response', source='network', status='NETWORK', **trace_args)
            self.last_response_source = "client_exception"
            self.last_http_status = None
            _diagnostic("http_exception", trace_id=self.trace_id, method=method,
                        endpoint=_safe_endpoint(path), exception_type=type(e).__name__,
                        source="client_exception", transport="proxy" if self.proxy else "direct")
            return {"error": "NETWORK", "message": "Koneksi gagal; detail sensitif disembunyikan."}


    async def check_token(self):
        """Ambil metadata Gateway; respons ini bukan bukti autentikasi identitas."""
        return await self._req("GET", "/gateway")

    async def me(self):
        result = await self._req("GET", "/users/@me")
        if isinstance(result, dict) and (
                'error' in result or (isinstance(result.get('id'), str) and result['id'].strip())):
            return result
        return {'error': 'IDENTITY_UNCONFIRMED', 'http_status': self.last_http_status,
                'source': 'upstream_unconfirmed', 'auth_failure': False,
                'message': 'Respons bukan identitas akun Discord yang terkonfirmasi.'}

    async def set_custom_status(self, text: str = "", emoji: str = "", status: str = ""):
        """Simpan status + custom status permanen via user settings (persisten walau gateway disconnect)."""
        payload = {"custom_status": None}
        if text or emoji:
            payload["custom_status"] = {"text": text or None}
            if emoji:
                payload["custom_status"]["emoji_name"] = emoji
        if status:
            payload["status"] = status
        return await self._req("PATCH", "/users/@me/settings", json=payload)

    async def get_guilds(self):
        return await self._req("GET", "/users/@me/guilds")

    async def get_channels(self, gid):
        return await self._req("GET", f"/guilds/{gid}/channels")

    async def get_channel(self, ch):
        """Detail 1 channel (buat baca slowmode asli: rate_limit_per_user)."""
        return await self._req("GET", f"/channels/{ch}")

    async def trigger_typing(self, ch: str):
        """Kirim sinyal 'sedang mengetik...' ke channel. Berlaku 10 detik di Discord."""
        await self._req("POST", f"/channels/{ch}/typing")

    async def send(self, ch: str, content: str, embed: Optional[dict] = None, react: str = "", typing_sim: bool = True, can_send=None):
        payload: dict = {}
        if content:
            payload["content"] = content

        if embed and embed.get("title"):
            e = {
                "title": str(embed.get("title")),
                "description": str(embed.get("desc", "")),
                "color": _color_to_int(embed.get("color")),
            }
            if embed.get("image"):
                e["image"] = {"url": str(embed["image"])}
            payload["embeds"] = [e]

        if not payload:
            return {"error": "EMPTY", "message": "Pesan kosong (isi teks atau embed)", "body": ""}

        if can_send is not None and not can_send():
            return {"error":"CANCELLED", "message":"Query dihentikan.", "body":""}

        # Typing simulation: selalu aktif, durasi 3-10 detik sesuai panjang teks
        if content:
            typing_delay = min(max(len(content) / 50.0, 3.0), 10.0)
            typing_result = await self._req("POST", f"/channels/{ch}/typing")
            if is_access_blocked(typing_result) or is_credential_rejection(typing_result):
                return typing_result
            await asyncio.sleep(typing_delay)

        if can_send is not None and not can_send():
            return {"error":"CANCELLED", "message":"Query dihentikan.", "body":""}
        res = await self._req("POST", f"/channels/{ch}/messages", json=payload)

        if "error" not in res and react and res.get("id"):
            await self._req("PUT", f"/channels/{ch}/messages/{res['id']}/reactions/{quote(react)}/@me")
        return res


GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"

class GatewayClient:
    # These failures cannot be repaired by reconnecting the same configuration.
    TERMINAL_CODES = {4004, 4010, 4011, 4012, 4013, 4014}

    def __init__(self, token: str, proxy: str = ""):
        self.token = token.strip()
        self.proxy = proxy.strip()
        self.ws = None
        self.session_id = None
        self.resume_gateway_url = None
        self.sequence = None
        self._heartbeat_interval = None
        self._heartbeat_task = None
        self._heartbeat_ack = True
        self._running = False
        self._task = None
        self._ready = asyncio.Event()
        self._finished = asyncio.Event()
        self.state = "disconnected"
        self.gateway_id = secrets.token_hex(8)
        self._ready_since = None
        self.terminal_code = _gateway_terminal.get(_credential_id(self.token))
        self.token_invalid = self.terminal_code == 4004
        self.on_auth_failure = None
        self.status = "online"
        self.custom_text = ""
        self.custom_emoji = ""
        self.activities = []

    async def start(self):
        if self._task and not self._task.done():
            return
        if self.terminal_code:
            self._terminal(self.terminal_code)
            self._finished.set()
            return
        if _denial_status(self.token) == 401:
            self._finished.set()
            return
        self._ready.clear()
        self._finished.clear()
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def start_and_wait_ready(self, timeout=15):
        await self.start()
        ready = asyncio.create_task(self._ready.wait())
        finished = asyncio.create_task(self._finished.wait())
        try:
            await asyncio.wait({ready, finished}, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
            return self._ready.is_set()
        finally:
            for task in (ready, finished):
                task.cancel()
            await asyncio.gather(ready, finished, return_exceptions=True)

    async def _stop_heartbeat(self):
        task, self._heartbeat_task = self._heartbeat_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop(self):
        self._running = False
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._stop_heartbeat()
        if self.ws and not self.ws.closed:
            await self.ws.close()
        self.ws = None
        self._ready.clear()
        self._finished.set()
        self.state = "stopped"

    def update_presence(self, status, custom_text, custom_emoji, activities):
        self.status = status
        self.custom_text = custom_text
        self.custom_emoji = custom_emoji
        self.activities = activities

    def _build_presence(self):
        acts = list(self.activities)
        if self.custom_text or self.custom_emoji:
            custom = {"type": 4, "name": "Custom Status", "state": self.custom_text or ""}
            if self.custom_emoji:
                custom["emoji"] = {"name": self.custom_emoji}
            acts.insert(0, custom)
        return {"op": 3, "d": {"since": 0, "activities": acts, "status": self.status, "afk": False}}

    def _terminal(self, code):
        self.terminal_code = code
        _gateway_terminal[_credential_id(self.token)] = code
        self.token_invalid = code == 4004
        trace_token(self.token, 'gateway_closed', origin='gateway', source='discord', status=code)
        self._running = False
        self.state = "auth_failed" if self.token_invalid else "configuration_failed"
        _diagnostic("gateway_terminal", close_code=code,
                    gateway_id=self.gateway_id,
                    token_invalid=self.token_invalid,
                    transport="proxy" if self.proxy else "direct")
        if self.token_invalid and self.on_auth_failure:
            try:
                self.on_auth_failure()
            except Exception:
                _diagnostic("gateway_status_persist_failed")

    async def _run(self):
        delay = 5
        try:
            while self._running and not self.terminal_code and _denial_status(self.token) != 401:
                self._connection_ready = False
                self._ready_since = None
                try:
                    await self._connect()
                except asyncio.CancelledError:
                    raise
                except aiohttp.WSServerHandshakeError as exc:
                    _diagnostic("gateway_handshake_failed", http_status=exc.status,
                                gateway_id=self.gateway_id,
                                transport="proxy" if self.proxy else "direct")
                    if exc.status in (401, 403):
                        # A rejected handshake is terminal for this run. 403 does
                        # not prove that the credential itself is invalid.
                        self._terminal(exc.status)
                except Exception as exc:
                    _diagnostic("gateway_exception", exception_type=type(exc).__name__,
                                gateway_id=self.gateway_id,
                                transport="proxy" if self.proxy else "direct")
                finally:
                    await self._stop_heartbeat()
                    self.ws = None
                    self._ready.clear()
                if not self._running or self.terminal_code or _denial_status(self.token) == 401:
                    break
                if self._ready_since is not None and time.monotonic() - self._ready_since >= 60:
                    delay = 5
                self.state = "backoff"
                _diagnostic("gateway_backoff", gateway_id=self.gateway_id, seconds=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
        finally:
            self._running = False
            await self._stop_heartbeat()
            self._finished.set()
            if not self.terminal_code:
                self.state = "stopped"

    async def _connect(self):
        connector = ProxyConnector.from_url(self.proxy) if self.proxy else None
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-A536E) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
            "Origin": "https://discord.com",
        }
        self.state = "connecting"
        _diagnostic("gateway_connect", gateway_id=self.gateway_id, transport="proxy" if self.proxy else "direct")
        async with aiohttp.ClientSession(connector=connector) as session:
            url = self.resume_gateway_url if self.session_id and self.sequence is not None else None
            async with session.ws_connect(url or GATEWAY_URL, headers=headers) as ws:
                self.ws = ws
                try:
                    async for msg in ws:
                        if not self._running or _denial_status(self.token) == 401:
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle(ws, json.loads(msg.data))
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                finally:
                    await self._stop_heartbeat()
                    _diagnostic("gateway_closed", close_code=ws.close_code,
                                gateway_id=self.gateway_id,
                                transport="proxy" if self.proxy else "direct")
                    if ws.close_code in self.TERMINAL_CODES:
                        self._terminal(ws.close_code)
                    elif ws.close_code in (4007, 4009):
                        self.session_id = None
                        self.sequence = None
                        self.resume_gateway_url = None

    async def _handle(self, ws, data):
        op, body = data.get("op"), data.get("d")
        if data.get("s") is not None:
            self.sequence = data["s"]
        if op == 10:
            await self._stop_heartbeat()
            self._heartbeat_interval = float(body["heartbeat_interval"]) / 1000
            if self._heartbeat_interval <= 0:
                raise ValueError("Invalid heartbeat interval")
            self._heartbeat_ack = True
            self.state = "identifying"
            if self.session_id and self.sequence is not None:
                await ws.send_str(json.dumps({"op": 6, "d": {
                    "token": self.token, "session_id": self.session_id, "seq": self.sequence}}))
            else:
                await self._identify(ws)
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
        elif op == 11:
            self._heartbeat_ack = True
        elif op == 1:
            self._heartbeat_ack = False
            await ws.send_str(json.dumps({"op": 1, "d": self.sequence}))
        elif op in (7, 9):
            _diagnostic("gateway_reconnect_requested", gateway_id=self.gateway_id, opcode=op)
            if op == 9 and body is not True:
                self.session_id = None
                self.resume_gateway_url = None
                self.sequence = None
            self.state = "reconnecting"
            self._ready.clear()
            await ws.close(code=4000)
        elif op == 0 and data.get("t") in ("READY", "RESUMED"):
            if data["t"] == "READY":
                self.session_id = body.get("session_id")
                # Only accept a Discord Gateway host, never an arbitrary URL.
                candidate = body.get("resume_gateway_url") or ""
                parsed = urlsplit(candidate)
                if (parsed.scheme == "wss" and not parsed.username and not parsed.password
                        and re.fullmatch(r"gateway(?:-[a-z0-9-]+)?\.discord\.gg", parsed.hostname or "")
                        and parsed.port in (None, 443) and not parsed.query and not parsed.fragment
                        and parsed.path in ("", "/")):
                    self.resume_gateway_url = candidate.rstrip("/") + "/?v=10&encoding=json"
            trace_token(self.token, 'gateway_ready', origin='gateway', source='discord')
            self.state = "ready"
            self._connection_ready = True
            self._ready_since = time.monotonic()
            await self.send_presence()
            self._ready.set()
            _diagnostic("gateway_ready", gateway_id=self.gateway_id, resumed=data["t"] == "RESUMED")

    async def _heartbeat_loop(self, ws):
        # Protocol jitter only; no traffic/fingerprint camouflage.
        try:
            await asyncio.sleep(random.random() * self._heartbeat_interval)
            while self._running and not ws.closed:
                if _denial_status(self.token) == 401:
                    await ws.close(code=4000)
                    return
                if not self._heartbeat_ack:
                    _diagnostic("gateway_heartbeat_ack_timeout", gateway_id=self.gateway_id)
                    self._ready.clear()
                    await ws.close(code=4000)
                    return
                self._heartbeat_ack = False
                await ws.send_str(json.dumps({"op": 1, "d": self.sequence}))
                await asyncio.sleep(self._heartbeat_interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _diagnostic("gateway_heartbeat_exception", gateway_id=self.gateway_id,
                        exception_type=type(exc).__name__)
            self._ready.clear()
            await ws.close(code=4000)

    async def _identify(self, ws):
        p = self._build_presence()["d"]
        payload = {
            "op": 2,
            "d": {
                "token": self.token,
                "capabilities": 16381,
                "properties": {
                    "os": "Android",
                    "browser": "Chrome",
                    "device": "Mobile",
                    "system_locale": "id-ID",
                    "browser_user_agent": "Mozilla/5.0 (Linux; Android 13; SM-A536E) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
                    "browser_version": "120.0.0.0",
                    "os_version": "13",
                },
                "presence": {
                    "status": p.get("status", "online"),
                    "since": 0,
                    "activities": p.get("activities", []),
                    "afk": False,
                },
                "compress": False,
                "client_state": {
                    "guild_versions": {},
                    "highest_last_message_id": "0",
                    "read_state_version": 0,
                    "user_guild_settings_version": -1,
                    "user_settings_version": -1,
                    "private_channels_version": "0",
                    "api_code_version": 0,
                },
            }
        }
        await ws.send_str(json.dumps(payload))


    async def send_presence(self):
        if (self.ws and not self.ws.closed and self.state == "ready"
                and not self.terminal_code and _denial_status(self.token) != 401):
            await self.ws.send_str(json.dumps(self._build_presence()))
            return True
        return False
