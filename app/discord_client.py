import asyncio
import hashlib
import json
import logging
import secrets
import time
from time import monotonic
from typing import Optional
from urllib.parse import quote

import aiohttp
from aiohttp_socks import ProxyConnector

from config import DISCORD_API
from app.token_diagnostics import trace_token

log = logging.getLogger("autopost.discord")

# Suppress repeated unauthorized requests briefly without persisting stale results.
DENIAL_TTL_SECONDS = 60.0
_denied_credentials = {}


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
        trace_args = dict(origin=self.trace_origin, account_id=self.trace_account_id,
                          request_id=request_id, path=path)
        track_response = path in {'/users/@me', '/users/@me/settings'}
        denied = _denial_status(self.token)
        if denied is not None:
            trace_token(self.token, 'response', source='cache', status=denied, **trace_args)
            return {"error": denied, "message": "Autentikasi atau akses ditolak."}
        if track_response:
            trace_token(self.token, 'begin', **trace_args)
        try:
            async with self.session.request(method, DISCORD_API + path, **kw) as r:
                if track_response or r.status in (401, 403):
                    trace_token(self.token, 'response', source='discord', status=r.status, **trace_args)
                if r.status in (401, 403):
                    if r.status == 401:
                        _deny(self.token, r.status)
                    log.warning("Discord authentication/access rejected: status %s", r.status)
                    return {"error": r.status, "message": "Autentikasi atau akses ditolak."}
                txt = await r.text()
                try:
                    log.warning(
                        "AUTH_DEBUG %s %s status=%s rl_remaining=%s rl_reset=%s",
                        method, path, r.status,
                        r.headers.get("X-RateLimit-Remaining"),
                        r.headers.get("X-RateLimit-Reset"),
                    )
                except Exception:
                    pass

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

                return json.loads(txt) if txt else {}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # network / proxy / timeout / json
            if track_response:
                trace_token(self.token, 'response', source='network', status='NETWORK', **trace_args)
            log.warning("Discord network request failed")
            return {"error": "NETWORK", "message": "Koneksi gagal; detail sensitif disembunyikan."}


    async def check_token(self):
        """Cek validitas token via /gateway (Anti-Revoke)."""
        return await self._req("GET", "/gateway")

    async def me(self):
        return await self._req("GET", "/users/@me")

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
            await self._req("POST", f"/channels/{ch}/typing")
            await asyncio.sleep(typing_delay)

        if can_send is not None and not can_send():
            return {"error":"CANCELLED", "message":"Query dihentikan.", "body":""}
        res = await self._req("POST", f"/channels/{ch}/messages", json=payload)

        if "error" not in res and react and res.get("id"):
            await self._req("PUT", f"/channels/{ch}/messages/{res['id']}/reactions/{quote(react)}/@me")
        return res


GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"

class GatewayClient:
    def __init__(self, token: str, proxy: str = ""):
        self.token = token.strip()
        self.proxy = proxy.strip()
        self.ws = None
        self.session_id = None
        self.sequence = None
        self._heartbeat_interval = None
        self._running = False
        self._task = None
        self.status = "online"
        self.custom_text = ""
        self.custom_emoji = ""
        self.activities = []

    async def start(self):
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def start_and_wait_ready(self, timeout=15):
        self._ready = asyncio.Event()
        self._running = True
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("Gateway ready timeout")

    async def stop(self):
        self._running = False
        if self.ws:
            await self.ws.close()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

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

    async def _run(self):
        while self._running and _denial_status(self.token) is None:
            try:
                await self._connect()
            except asyncio.CancelledError:
                break
            except aiohttp.WSServerHandshakeError as e:
                if e.status in (401, 403):
                    trace_token(self.token, 'response', origin='gateway', source='discord', status=e.status)
                    if e.status == 401:
                        _deny(self.token, e.status)
                    break
                log.warning("Gateway handshake failed")
                await asyncio.sleep(10)
            except Exception:
                log.warning("Gateway error")
                await asyncio.sleep(10)
        self._running = False

    async def _connect(self):
        connector = None
        if self.proxy:
            from aiohttp_socks import ProxyConnector
            connector = ProxyConnector.from_url(self.proxy)
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-A536E) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
            "Origin": "https://discord.com",
        }
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.ws_connect(GATEWAY_URL, headers=headers) as ws:
                self.ws = ws
                async for msg in ws:
                    if not self._running or _denial_status(self.token) is not None:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        await self._handle(ws, data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                if ws.close_code == 4004:
                    trace_token(self.token, 'gateway_closed', origin='gateway', source='discord', status=4004)
                    _deny(self.token, 401)

    async def _handle(self, ws, data):
        op = data.get("op")
        d = data.get("d")
        s = data.get("s")
        if s:
            self.sequence = s
        if op == 10:
            self._heartbeat_interval = d["heartbeat_interval"] / 1000
            asyncio.create_task(self._heartbeat_loop(ws))
            await self._identify(ws)
        elif op == 0:
            t = data.get("t")
            if t == "READY":
                trace_token(self.token, 'gateway_ready', origin='gateway', source='discord')
                self.session_id = d.get("session_id")
                log.info("Gateway READY: %s", d.get("user", {}).get("username"))
                await asyncio.sleep(1)
                await ws.send_str(json.dumps(self._build_presence()))
                await asyncio.sleep(2)
                await ws.send_str(json.dumps(self._build_presence()))
                if hasattr(self, '_ready'):
                    self._ready.set()
                await self.send_presence()
        elif op == 1:
            await ws.send_str(json.dumps({"op": 1, "d": self.sequence}))

    async def _heartbeat_loop(self, ws):
        await asyncio.sleep(self._heartbeat_interval * 0.9)
        while self._running and not ws.closed:
            if _denial_status(self.token) is not None:
                await ws.close()
                break
            try:
                await ws.send_str(json.dumps({"op": 1, "d": self.sequence}))
                await asyncio.sleep(self._heartbeat_interval)
            except Exception:
                break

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
        if self.ws and not self.ws.closed and _denial_status(self.token) is None:
            await self.ws.send_str(json.dumps(self._build_presence()))
