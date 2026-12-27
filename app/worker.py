import asyncio
import json
import logging
import random
import time
import threading
from datetime import datetime, timedelta

import aiohttp
from sqlalchemy import or_

from app.account_status import record_auth_observation
from app.credentials import CredentialError, decrypt_credential

from app.discord_client import Discord, is_access_blocked, is_credential_rejection
from app.models import Account, Query, Log, User, UserLicense, SessionLocal, utcnow, ChannelState, effective_account_proxy, ProxyConfigurationError


def _dec_token(enc: str) -> str:
    return decrypt_credential(enc)


log = logging.getLogger("autopost.worker")

# Process-local runtime snapshots. They are intentionally reported as unconfirmed
# after a process restart until fresh heartbeats are observed.
_worker_runtime: dict = {}
_scheduler_runtime: dict = {}
_worker_runtime_lock = threading.Lock()


def _mark_worker(q_id: int, status: str = "running", error: str = None, clear_error: bool = False):
    now = utcnow().isoformat() + "Z"
    with _worker_runtime_lock:
        state = _worker_runtime.setdefault(q_id, {"started_at": now})
        state["heartbeat_at"] = now
        state["status"] = status
        if error:
            state["last_error"] = str(error)[:500]
        elif clear_error:
            state.pop("last_error", None)


def _forget_worker(q_id: int):
    with _worker_runtime_lock:
        _worker_runtime.pop(q_id, None)


def _mark_scheduler(status: str = "running", error: str = None, clear_error: bool = False):
    now = utcnow().isoformat() + "Z"
    with _worker_runtime_lock:
        _scheduler_runtime["heartbeat_at"] = now
        _scheduler_runtime["status"] = status
        if error:
            _scheduler_runtime["last_error"] = str(error)[:500]
        elif clear_error:
            _scheduler_runtime.pop("last_error", None)

MIN_DELAY_SEC = 5.0

# ── Koordinasi giliran bypass (global per user_id) ────────────────────────
# Cara kerja:
#   - _global_turn[uid]        : indeks akun yang sedang "jalan" sekarang
#   - _bypass_pending[uid]     : jumlah query yang belum selesai giliran ini
#   - _bypass_lock[uid]        : Lock untuk update _global_turn & _bypass_pending
#   - _bypass_advance[uid]     : Event yang di-set saat turn naik
#
# Setiap run_query_loop (bypass) melakukan:
#   1. Ambil cur_turn di bawah lock, daftarkan diri (+1 pending)
#   2. Jalankan _post_once(cfg, cur_turn)
#   3. Di bawah lock: kurangi pending; kalau pending == 0 → naikan turn & set event
#   4. Tunggu event advance kalau cur_turn != global_turn (semua query satu giliran)

_global_turn:    dict = {}   # {uid: int}  — indeks akun aktif
_bypass_pending: dict = {}
_bypass_turn_started: dict = {}
_channel_turn: dict = {}
_account_send_locks: dict = {}
RETRY_SLEEP_MAX = 15.0

def _get_owner_majority_step(owner_id: int, fallback: float) -> float:
    try:
        with SessionLocal() as db:
            rows = db.query(Query.delay_min, Query.delay_random_min).filter(
                Query.owner_id == owner_id,
                Query.query_type == "bypass",
                Query.status == "active",
            ).all()
            counts = {}
            for d_min, d_rand in rows:
                raw = max(float(d_min or 0) * 60.0 + float(d_rand or 0) * 60.0, float(MIN_DELAY_SEC))
                bucket = float(max(round(raw / 60.0) * 60.0, float(MIN_DELAY_SEC)))
                counts[bucket] = counts.get(bucket, 0) + 1
            if counts:
                return max(counts.items(), key=lambda kv: kv[1])[0]
    except Exception:
        pass
    return fallback

def _get_global_wave_turn(owner_id: int, delay_sec: float, q_id: int = None) -> int:
    raw_step = max(float(delay_sec or 60.0), float(MIN_DELAY_SEC))
    step = float(max(round(raw_step / 60.0) * 60.0, float(MIN_DELAY_SEC)))
    maj_step = _get_owner_majority_step(owner_id, step)
    now = time.time()
    try:
        from sqlalchemy import text as _sql_text
        with SessionLocal() as db:
            db.execute(_sql_text("""
                CREATE TABLE IF NOT EXISTS owner_wave_state (
                    owner_id INTEGER PRIMARY KEY,
                    anchor_ts DOUBLE PRECISION NOT NULL,
                    anchor_turn INTEGER NOT NULL,
                    step_sec DOUBLE PRECISION NOT NULL
                )
            """))
            row = db.execute(
                _sql_text("SELECT anchor_ts, anchor_turn FROM owner_wave_state WHERE owner_id = :oid"),
                {"oid": owner_id},
            ).fetchone()
            if not row:
                db.execute(
                    _sql_text("""
                        INSERT INTO owner_wave_state (owner_id, anchor_ts, anchor_turn, step_sec)
                        VALUES (:oid, :ts, 0, :step)
                        ON CONFLICT (owner_id) DO NOTHING
                    """),
                    {"oid": owner_id, "ts": now, "step": maj_step},
                )
                db.commit()
                base_turn = 0
            else:
                anchor_ts, anchor_turn = float(row[0]), int(row[1])
                base_turn = anchor_turn + int(max(0.0, now - anchor_ts) // maj_step)

            # Jika channel punya interval khusus (mis. 6 jam / 3600s berbeda dari mayoritas 20m / 1200s),
            # simpan urutannya di query_special_turn agar wajib maju +1 urut (3->4->5->6->7->8) tiap post!
            if abs(step - maj_step) > 60.0 and q_id is not None:
                db.execute(_sql_text("""
                    CREATE TABLE IF NOT EXISTS query_special_turn (
                        q_id INTEGER PRIMARY KEY,
                        cur_turn INTEGER NOT NULL,
                        last_post_ts DOUBLE PRECISION NOT NULL
                    )
                """))
                srow = db.execute(
                    _sql_text("SELECT cur_turn, last_post_ts FROM query_special_turn WHERE q_id = :qid"),
                    {"qid": q_id},
                ).fetchone()
                if not srow:
                    db.execute(
                        _sql_text("INSERT INTO query_special_turn (q_id, cur_turn, last_post_ts) VALUES (:qid, :t, 0)"),
                        {"qid": q_id, "t": base_turn},
                    )
                    db.commit()
                    return base_turn
                cur_t, last_ts = int(srow[0]), float(srow[1])
                if last_ts > 0 and (now - last_ts) >= (step * 0.75):
                    cur_t += 1
                    db.execute(
                        _sql_text("UPDATE query_special_turn SET cur_turn = :t, last_post_ts = 0 WHERE q_id = :qid"),
                        {"t": cur_t, "qid": q_id},
                    )
                    db.commit()
                return cur_t
            return base_turn
    except Exception:
        return int(now // step)

def _get_query_owner_id(q_id: int) -> int | None:
    """Ambil owner_id dari query via akun pertama bypass_data."""
    db = SessionLocal()
    try:
        q = db.get(Query, q_id)
        if not q:
            return None
        try:
            targets = json.loads(q.bypass_data or "[]")
        except ValueError:
            return None
        if not targets:
            return None
        acc = db.get(Account, targets[0].get("account_id"))
        return acc.owner_id if acc else None
    except Exception:
        return None
    finally:
        db.close()

def _initial_wait(q_id: int, delay_sec: float) -> float:
    # FIX-429: sisa cooldown sejak last_run
    db = SessionLocal()
    try:
        q = db.get(Query, q_id)
        if not q or not q.last_run:
            return 0.0
        return max(0.0, delay_sec - (utcnow() - q.last_run).total_seconds())
    except Exception:
        return 0.0
    finally:
        db.close()

def _load_cfg(q_id: int):
    """Snapshot config query (session pendek, ga ditahan selama sleep). None = query udah dihapus."""
    db = SessionLocal()
    try:
        q = db.get(Query, q_id)
        if not q:
            return None
        try:
            targets = json.loads(q.bypass_data or "[]")
        except ValueError:
            targets = []
        active_ids = {aid for aid, in db.query(Account.id).filter(Account.id.in_([target.get('account_id') for target in targets]), Account.deleted_at.is_(None)).all()}
        targets = [target for target in targets if target.get('account_id') in active_ids]
        try:
            embed = json.loads(q.embed_json or "{}")
        except ValueError:
            embed = {}
        n = max(len(targets), 1) if q.query_type == "bypass" else 1
        import random as _random
        base_delay = max(float(q.delay_min or 1) * 60.0 / n, MIN_DELAY_SEC)
        rand_sec = float(getattr(q, 'delay_random_min', 0) or 0) * 60.0
        delay = base_delay + _random.uniform(0, rand_sec) if rand_sec > 0 else base_delay
        return {
            "id": q.id, "type": q.query_type, "status": q.status, "targets": targets,
            "content": q.content or "", "embed": embed if isinstance(embed, dict) else {},
            "webhook": q.webhook_url or "", "channel_id": q.channel_id,
            "channel_name": (q.channel_name or "").lstrip("#"), "delay_sec": delay,
            "typing_sim": bool(getattr(q, "typing_sim", False)),
            "last_run": q.last_run,
            "last_turn": int(getattr(q, "last_turn", 0) or 0),
        }
    finally:
        db.close()


def _load_channel_turn(q_id: int) -> int:
    if q_id in _channel_turn:
        return _channel_turn[q_id]
    try:
        import sqlite3
        with sqlite3.connect("/var/www/Lepost/data.db") as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS query_turn_state (q_id INTEGER PRIMARY KEY, turn INTEGER NOT NULL DEFAULT 0)")
            row = conn.execute("SELECT turn FROM query_turn_state WHERE q_id = ?", (q_id,)).fetchone()
            val = int(row[0]) if row else 0
            _channel_turn[q_id] = val
            return val
    except Exception:
        return 0

def _save_channel_turn(q_id: int, turn: int) -> None:
    _channel_turn[q_id] = turn
    try:
        import sqlite3
        with sqlite3.connect("/var/www/Lepost/data.db") as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS query_turn_state (q_id INTEGER PRIMARY KEY, turn INTEGER NOT NULL DEFAULT 0)")
            conn.execute("INSERT INTO query_turn_state (q_id, turn) VALUES (?, ?) ON CONFLICT(q_id) DO UPDATE SET turn=excluded.turn", (q_id, turn))
            conn.commit()
    except Exception:
        pass

def _bp_lock(uid: int) -> asyncio.Lock:
    if uid not in _bypass_lock:
        _bypass_lock[uid] = asyncio.Lock()
    return _bypass_lock[uid]

def _bp_event(uid: int) -> asyncio.Event:
    if uid not in _bypass_advance:
        _bypass_advance[uid] = asyncio.Event()
    return _bypass_advance[uid]

def _account_channel_cooldown_remaining(acc_id: int, ch_id: str) -> float:
    """Sisa cooldown akun ini di channel ini (detik). 0 = sudah boleh kirim."""
    db = SessionLocal()
    try:
        row = db.query(ChannelState).filter_by(
            account_id=acc_id,
            channel_id=str(ch_id)
        ).first()
        if row is None or row.next_allowed_at is None:
            return 0.0
        remaining = (row.next_allowed_at - utcnow()).total_seconds()
        return max(0.0, remaining)
    except Exception:
        return 0.0
    finally:
        db.close()

def _claim_account_channel(acc_id: int, ch_id: str, gap_sec: float) -> bool:
    """Cek apakah akun ini boleh kirim ke channel ini sekarang.
    True = boleh kirim, False = akun ini baru posting ke channel ini (cooldown belum habis)."""
    db = SessionLocal()
    try:
        now = utcnow()
        until = now + timedelta(seconds=max(float(gap_sec), MIN_DELAY_SEC))
        row = db.query(ChannelState).filter_by(
            account_id=acc_id,
            channel_id=str(ch_id)
        ).first()
        
        if row is None:
            # Belum pernah posting, buat record baru
            db.add(ChannelState(
                account_id=acc_id,
                channel_id=str(ch_id),
                next_allowed_at=until
            ))
            try:
                db.commit()
                return True
            except Exception:
                db.rollback()
                return False
        
        # Cek apakah cooldown sudah habis
        if row.next_allowed_at is None or row.next_allowed_at <= now:
            # Boleh posting, update cooldown baru
            row.next_allowed_at = until
            db.commit()
            return True
        else:
            # Masih cooldown
            return False
    except Exception:
        db.rollback()
        log.warning("Gagal claim account %s channel %s, kirim tetap dilanjutkan", acc_id, ch_id, exc_info=True)
        return True
    finally:
        db.close()

def _set_account_channel_cooldown(acc_id: int, ch_id: str, seconds: float):
    """Tandai akun ini tidak boleh kirim ke channel ini selama N detik (mis. abis kena 429)."""
    db = SessionLocal()
    try:
        until = utcnow() + timedelta(seconds=max(float(seconds), 1.0))
        row = db.query(ChannelState).filter_by(
            account_id=acc_id,
            channel_id=str(ch_id)
        ).first()
        
        if row is None:
            db.add(ChannelState(
                account_id=acc_id,
                channel_id=str(ch_id),
                next_allowed_at=until
            ))
        else:
            row.next_allowed_at = until
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

async def _channel_slowmode(dc: Discord, ch_id) -> float:
    """Slowmode asli channel dari Discord (detik). 0 kalau gagal dibaca."""
    res = await dc.get_channel(ch_id)
    if is_access_blocked(res) or is_credential_rejection(res):
        raise _DeliveryBlocked(res)
    if not isinstance(res, dict) or "error" in res:
        return 0.0
    try:
        return float(res.get("rate_limit_per_user") or 0)
    except (TypeError, ValueError):
        return 0.0

def _log(qid, level: str, msg: str):
    db = SessionLocal()
    try:
        db.add(Log(query_id=qid, level=level, message=str(msg)[:1000]))
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _load_acc(acc_id):
    db = SessionLocal()
    try:
        a = db.get(Account, acc_id)
        if not a or a.deleted_at is not None:
            return None
        return {"id": a.id, "credential_version": a.token_enc,
                "label": a.label, "token": _dec_token(a.token_enc),
                "proxy": effective_account_proxy(db, a), "user": a.discord_username}
    finally:
        db.close()


def _touch(q_id: int, turn: int = None):
    db = SessionLocal()
    try:
        q = db.get(Query, q_id)
        if q:
            q.last_run = utcnow()
            if turn is not None:
                q.last_turn = turn
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _posting_allowed(q_id: int) -> bool:
    """Read current entitlements before sending. DB errors reach the worker retry loop."""
    with SessionLocal() as db:
        query = db.get(Query, q_id)
        if not query or query.status != "active":
            return False
        try:
            targets = json.loads(query.bypass_data or "[]")
            active_ids = {aid for aid, in db.query(Account.id).filter(Account.id.in_([target.get('account_id') for target in targets]), Account.deleted_at.is_(None)).all()}
            targets = [target for target in targets if target.get('account_id') in active_ids]
            if len(targets) < (2 if query.query_type == 'bypass' else 1):
                return False
            account = db.get(Account, int(targets[0]["account_id"]))
        except (IndexError, KeyError, ValueError, TypeError):
            return False
        owner = db.get(User, account.owner_id) if account else None
        if not owner or owner.is_suspended:
            return False
        if owner.is_admin:
            return True
        license_row = db.query(UserLicense).filter_by(user_id=owner.id).first()
        if not license_row or (license_row.expires_at and license_row.expires_at <= utcnow()):
            return False
        return query.query_type != "bypass" or license_row.allow_bypass


_INVALID_TOKEN = "INVALID_TOKEN"  # sentinel return value dari _validate_token
_ROUTE_BLOCKED = "ROUTE_BLOCKED"
_SKIPPED = "SKIPPED"  # akun di-skip karena slowmode/cooldown, coba akun berikutnya


class _DeliveryBlocked(Exception):
    def __init__(self, result):
        self.result = result


def _record_credential_rejection(acc, result, checked_at, *, authenticated=False):
    if not acc.get('id') or not acc.get('credential_version'):
        return
    try:
        with SessionLocal() as db:
            record_auth_observation(db, acc['id'], acc['credential_version'], result, checked_at,
                                    authenticated=authenticated)
    except Exception:
        # Persistence failure must not make a rejected credential usable again.
        log.warning('Status penolakan kredensial tidak dapat disimpan.')


async def _validate_token(acc: dict, qid: int):
    """Cek token masih valid sebelum mulai posting.
    Return True kalau OK, False kalau error sementara (network/429),
    'INVALID_TOKEN' hanya untuk penolakan kredensial API Discord terkonfirmasi;
    'ROUTE_BLOCKED' untuk menjeda query tanpa menonaktifkan akun."""
    try:
        checked_at = utcnow()
        async with Discord(acc["token"], acc["proxy"]) as dc:
            res = await dc.me()
        if "error" in res:
            code = res.get("error")
            msg = res.get("message", "")
            _record_credential_rejection(acc, res, checked_at)
            if is_credential_rejection(res):
                _log(qid, "ERROR", f"[{acc['label']}] Autentikasi ditolak API Discord. Query dihentikan otomatis. Ganti token lewat menu Akun → Edit Token.")
                return _INVALID_TOKEN
            elif is_access_blocked(res):
                _log(qid, "ERROR", f"[{acc['label']}] Rute/akses diblokir ({code}). Query dijeda untuk ditinjau; token tidak dinyatakan invalid.")
                return _ROUTE_BLOCKED
            elif code == 429:
                retry_after = res.get("retry_after") or ""
                retry_msg = f"Coba lagi dalam {retry_after}s." if retry_after else "Coba lagi nanti."
                _log(qid, "ERROR", f"[{acc['label']}] Rate limit saat validasi token (429). {retry_msg}")
            elif code == "NETWORK":
                _log(qid, "ERROR", f"[{acc['label']}] Gagal konek ke Discord saat validasi: {msg}. Cek proxy/internet.")
            else:
                _log(qid, "ERROR", f"[{acc['label']}] Validasi token gagal ({code}): {msg}")
            return False
        _record_credential_rejection(acc, res, checked_at, authenticated=True)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _log(qid, "ERROR", f"[{acc['label']}] Pemeriksaan kredensial gagal.")
        return False


async def _post_once(cfg: dict, turn: int) -> bool:
    """Kirim 1 pesan sesuai giliran. Return True kalau attempt dilakukan, False kalau skip (akun hilang/no targets)."""
    qid = cfg["id"]
    targets = cfg["targets"]
    if not targets:
        _log(qid, "ERROR", "Query ga punya akun. Edit query ini dulu.")
        return False

    if cfg["type"] == "bypass":
        ordered_targets = sorted(targets, key=lambda t: int(t.get("account_id") or 0)) if cfg.get("type") == "bypass" else targets
        target = ordered_targets[turn % len(ordered_targets)]
        txt = target.get("content", "")
    else:
        target = targets[0]
        txt = cfg["content"]
    txt = str(txt or "").replace("{date}", datetime.now().strftime("%Y-%m-%d"))

    acc = _load_acc(target.get("account_id"))
    if not acc:
        _log(qid, "ERROR", f"Akun ID {target.get('account_id')} ga ketemu (kehapus?). Giliran di-skip.")
        return False

    acc_id = target.get("account_id")
    chan = cfg["channel_name"] or cfg["channel_id"]
    log.info("Query %s: giliran %s (@%s) -> #%s", qid, acc["label"], acc["user"], chan)

    checked_at = utcnow()
    async with Discord(acc["token"], acc["proxy"]) as dc:
        try:
            slow = await _channel_slowmode(dc, cfg["channel_id"])
        except _DeliveryBlocked as blocked:
            if is_credential_rejection(blocked.result):
                _record_credential_rejection(acc, blocked.result, checked_at)
                return _INVALID_TOKEN
            slow = 0.0
        gap = max(slow + 2.0, MIN_DELAY_SEC)

        # Cek apakah akun ini masih cooldown di channel ini
        db_remaining = _account_channel_cooldown_remaining(acc_id, cfg["channel_id"])
        if False and db_remaining > 0 and slow == 0.0:
            _set_account_channel_cooldown(acc_id, cfg["channel_id"], 0)
        elif db_remaining > 0 and slow > 0 and db_remaining > slow + 2.0:
            # Sisa cooldown DB lebih panjang dari slowmode Discord asli
            _set_account_channel_cooldown(acc_id, cfg["channel_id"], slow + 2.0)
            log.info("Query %s: cooldown akun %s dipercepat sesuai slowmode Discord (%ds)", qid, acc["label"], int(slow))

        # Anti-dobel per AKUN: cek apakah akun ini boleh posting ke channel ini
        if not _claim_account_channel(acc_id, cfg["channel_id"], gap):
            rem_wait = _account_channel_cooldown_remaining(acc_id, cfg["channel_id"])
            if cfg.get("type") == "bypass" and 0 < rem_wait <= 600:
                log.info("Query %s: [%s] menunggu sisa slowmode %.0fs di #%s agar tidak dilewati", qid, acc["label"], rem_wait, chan)
                await asyncio.sleep(rem_wait + 1.5)
                if not _posting_allowed(qid):
                    return False
                _oid = _get_query_owner_id(qid)
                if _oid is not None:
                    _latest_turn = _get_global_wave_turn(_oid, cfg["delay_sec"], q_id=qid)
                    target = ordered_targets[_latest_turn % len(ordered_targets)]
                    acc_id = target["account_id"]
                    acc = _load_acc(acc_id)
                    if not acc:
                        return False
                    txt = (target.get("content") or "").strip() or cfg["content"]
                _claim_account_channel(acc_id, cfg["channel_id"], gap)
            else:
                _log(qid, "INFO", f"[{acc['label']}] Akun ini baru posting ke #{chan} (slowmode {int(slow)}s). Giliran dilewati biar ga kena 429.")
                return True  # turn naik, nunggu delay normal sebelum coba akun berikutnya

        acc_lock = _account_send_locks.setdefault((cfg.get("type", "auto"), acc_id), asyncio.Lock())
        async with acc_lock:
            if not _posting_allowed(qid):
                return False
            res = None
            for _attempt in range(4):
                log.info("Query %s: mencoba kirim ke #%s (slow=%ss, attempt=%s)", qid, chan, int(slow), _attempt + 1)
                res = await dc.send(cfg["channel_id"], txt, cfg["embed"], typing_sim=cfg.get("typing_sim", False), can_send=lambda: _posting_allowed(qid))
                _err_str = str(res.get("error", "")) if isinstance(res, dict) else ""
                _code_val = res.get("error") if isinstance(res, dict) else None
                if isinstance(res, dict) and "error" not in res:
                    break
                if (_code_val in (502, 503, 504) or "network" in _err_str.lower() or "timeout" in _err_str.lower() or "koneksi" in _err_str.lower()) and _attempt < 3:
                    await asyncio.sleep(random.uniform(5.0, 8.0))
                    continue
                break
            log.info("Query %s: hasil kirim -> %s", qid, res.get("error", "OK") if isinstance(res, dict) else res)
            await asyncio.sleep(random.uniform(1.5, 3.0) if cfg.get("type") == "bypass" else random.uniform(3.0, 7.0))

        # Kena slowmode: tunggu sesuai retry_after lalu kirim ulang sekali
        if isinstance(res, dict) and res.get("error") == 429:
            wait = float(res.get("retry_after") or 5) + 1.5
            _set_account_channel_cooldown(acc_id, cfg["channel_id"], wait)
            max_wait = 600.0 if cfg.get("type") == "bypass" else RETRY_SLEEP_MAX
            if wait <= max_wait and _posting_allowed(qid):
                log.info("Query %s: [%s] kena 429 sisa %.0fs di #%s, menunggu lalu kirim ulang", qid, acc["label"], wait, chan)
                await asyncio.sleep(wait)
                if _posting_allowed(qid):
                    res = await dc.send(cfg["channel_id"], txt, cfg["embed"], typing_sim=cfg.get("typing_sim", False), can_send=lambda: _posting_allowed(qid))
                    if isinstance(res, dict) and "error" not in res:
                        _claim_account_channel(acc_id, cfg["channel_id"], gap)

    if res.get('error') == 'CANCELLED':
        return False
    if "error" in res:
        code = res.get("error")
        detail = res.get("message") or ""
        _record_credential_rejection(acc, res, checked_at)
        if is_credential_rejection(res):
            _log(qid, "ERROR", f"[{acc['label']}] Autentikasi atau akses ditolak ({code}). Request dihentikan.")
            return _INVALID_TOKEN
        elif is_access_blocked(res):
            if code == 403 or (cfg.get("type") == "bypass" and len(cfg.get("targets") or []) > 1):
                _log(qid, "INFO", f"[{acc['label']}] Akses channel ditolak ({code}: belum join server / tidak ada izin), melewati giliran.")
                return True
            _log(qid, "ERROR", f"[{acc['label']}] Rute/akses diblokir ({code}). Query dijeda; token tidak ditandai invalid.")
            return _ROUTE_BLOCKED
        elif code == 429:
            retry_after = float(res.get("retry_after") or 5)
            _set_account_channel_cooldown(acc_id, cfg["channel_id"], retry_after)
            _log(qid, "INFO", f"[{acc['label']}] Akun ini baru posting ke #{chan} (slowmode {int(retry_after)}s). Giliran dilewati biar ga kena 429.")
        elif code == "NETWORK":
            _log(qid, "ERROR", f"[{acc['label']}] Gagal kirim (network error): {detail}")
        else:
            _log(qid, "ERROR", f"[{acc['label']}] Gagal ({code}): {detail}"[:1000])
        return True

    _record_credential_rejection(acc, res, checked_at, authenticated=True)
    _log(qid, "SUCCESS", f"[{acc['label']}] Sukses ke #{chan}")

    if cfg["webhook"]:
        try:
            now_str = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
            preview = txt[:200] + ("..." if len(txt) > 200 else "")
            safe_preview = preview.replace("```", "'''")
            safe_label = acc['label'].replace("`", "'")
            embed_payload = {
                "embeds": [{
                    "title": "📨 Auto Post Report",
                    "color": 0x27ae60,
                    "fields": [
                        {"name": "✅ Status",   "value": "Sukses",                  "inline": True},
                        {"name": "👤 Akun",     "value": f"`{safe_label}`",         "inline": True},
                        {"name": "📢 Channel",  "value": f"`#{chan}`",               "inline": True},
                        {"name": "📝 Pesan",    "value": f"```{safe_preview}```",   "inline": False},
                    ],
                    "footer": {"text": "LePost • Auto Poster"},
                    "timestamp": now_str,
                }]
            }
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
                async with s.post(cfg["webhook"], json=embed_payload) as r:
                    if r.status >= 400:
                        _log(qid, "ERROR", f"Webhook tembusan gagal ({r.status})")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log(qid, "ERROR", "Webhook tembusan gagal.")

    return True


async def run_query_loop(q_id: int):
    _mark_worker(q_id, "starting")
    log.info("Worker nyala buat Query ID %s", q_id)
    first = True   # post pertama langsung jalan, berikutnya nunggu delay
    validated = False  # sudah validasi token?
    last_status = "active"  # tracking status sebelumnya buat re-validasi
    last_token_hash: dict = {}  # {account_id: hash(token)} buat deteksi token berubah

    # Ambil owner untuk koordinasi global turn
    owner_id = _get_query_owner_id(q_id)
    log.info("Worker query %s: owner_id=%s", q_id, owner_id)

    while True:
        try:
            _mark_worker(q_id, "running")
            cfg = _load_cfg(q_id)
            if cfg is None:
                _forget_worker(q_id)
                return  # query dihapus -> worker berhenti
            if cfg["status"] != "active":
                _mark_worker(q_id, "stopped")
                # Bug #3 fix: reset validated saat distop, supaya re-validasi pas distart lagi
                if last_status == "active":
                    validated = False
                    first = True
                    last_token_hash = {}
                last_status = cfg["status"]
                await asyncio.sleep(5)
                continue
            last_status = "active"

            # Deteksi token berubah saat query sedang aktif (misal user ganti token)
            # Kalau ada token yang berubah, reset validated & first supaya langsung
            # re-validasi dan posting tanpa nunggu cooldown akun lama
            targets = cfg.get("targets", [])
            token_changed = False
            for t in targets:
                aid = t.get("account_id")
                acc = _load_acc(aid)
                if not acc:
                    continue
                cur_hash = hash(acc["token"])
                if last_token_hash.get(aid) is not None and last_token_hash[aid] != cur_hash:
                    token_changed = True
                last_token_hash[aid] = cur_hash
            if token_changed:
                log.info("Query %s: token berubah, melanjutkan jadwal tanpa re-validasi massal", q_id)
                validated = True

            # Lewati tembakan massal GET /users/@me saat startup/ganti token (token sudah divalidasi saat simpan)
            if False and not validated:
                await asyncio.sleep(random.uniform(1.0, 12.0))
                targets = cfg.get("targets", [])
                if targets:
                    all_ok = True
                    blocked_route = False
                    validation_pending = False
                    checked = set()
                    for t in targets:
                        aid = t.get("account_id")
                        if aid in checked:
                            continue
                        checked.add(aid)
                        acc = _load_acc(aid)
                        if not acc:
                            _log(q_id, "ERROR", f"Akun ID {aid} ga ketemu (kehapus?)")
                            all_ok = False
                            continue
                        ok = await _validate_token(acc, q_id)
                        if ok == _INVALID_TOKEN:
                            all_ok = False
                        elif ok == _ROUTE_BLOCKED:
                            all_ok = False
                            blocked_route = True
                        elif not ok:
                            validation_pending = True
                            _log(q_id, "INFO", f"[{acc['label']}] Validasi belum berhasil. Pengiriman ditunda sampai giliran validasi berikutnya.")
                    if not all_ok:
                        if blocked_route:
                            _log(q_id, "INFO", "Validasi rute dibatasi Cloudflare sementara; menunggu 60 detik sebelum mencoba lagi.")
                            await asyncio.sleep(60)
                            continue
                        db = SessionLocal()
                        try:
                            q = db.get(Query, q_id)
                            if q:
                                q.status = "stopped"
                                db.commit()
                        finally:
                            db.close()
                        _log(q_id, "INFO", "Query dihentikan karena validasi akun tidak berhasil.")
                        _mark_worker(q_id, "stopped")
                        return
                    if validation_pending:
                        if cfg.get("type") == "auto":
                            await asyncio.sleep(15.0)
                            continue
                        # Keep the normal schedule; never post on an unconfirmed check.
                        await asyncio.sleep(max(float(cfg['delay_sec']), MIN_DELAY_SEC))
                        continue
                # Set validated=True SETELAH validasi selesai tanpa exception
                validated = True

            if first:
                if not cfg.get("last_run"):
                    wait_sec = 0.0
                elif owner_id is not None and cfg["type"] == "bypass":
                    _raw_s = max(float(cfg["delay_sec"] or 60.0), float(MIN_DELAY_SEC))
                    _step_s = float(max(round(_raw_s / 60.0) * 60.0, float(MIN_DELAY_SEC)))
                    _rem_wave = _step_s - (time.time() % _step_s)
                    wait_sec = _rem_wave if 15.0 <= _rem_wave <= _step_s else 0.0
                else:
                    wait_sec = _initial_wait(q_id, cfg["delay_sec"])
            elif owner_id is not None and cfg["type"] == "bypass":
                # Sinkronkan target bangun ke kelipatan gelombang agar semua channel hanya berselisih beberapa detik
                _raw_s = max(float(cfg["delay_sec"] or 60.0), float(MIN_DELAY_SEC))
                _step_s = float(max(round(_raw_s / 60.0) * 60.0, float(MIN_DELAY_SEC)))
                _rem_wave = _step_s - (time.time() % _step_s)
                wait_sec = _rem_wave if 30.0 <= _rem_wave <= _step_s else _step_s
            else:
                wait_sec = cfg["delay_sec"]
            if wait_sec > 0:
                # Tidur dalam potongan kecil supaya bisa deteksi stop
                elapsed = 0.0
                TICK = 10.0
                base_last_run = cfg.get("last_run")
                while elapsed < wait_sec:
                    cfg = _load_cfg(q_id)
                    if cfg is None:
                        _forget_worker(q_id)
                        return
                    if cfg["status"] != "active":
                        break
                    # Reset cooldown manual (atau edit query) mengubah last_run -> bangun lebih awal
                    if cfg.get("last_run") != base_last_run:
                        log.info("Query %s: last_run berubah, tidur dipotong (reset cooldown)", q_id)
                        break
                    _mark_worker(q_id, "running")
                    sleep_chunk = min(TICK, wait_sec - elapsed)
                    await asyncio.sleep(sleep_chunk)
                    elapsed += sleep_chunk
                cfg = _load_cfg(q_id)
                if cfg is None:
                    _forget_worker(q_id)
                    return
                if cfg["status"] != "active":
                    continue
            first = False

            # Cek lisensi owner setiap giliran — kalau expired, stop query otomatis
            if not _posting_allowed(q_id):
                db = SessionLocal()
                try:
                    q = db.get(Query, q_id)
                    if q and q.status == "active":
                        q.status = "stopped"
                        db.commit()
                except Exception:
                    db.rollback()
                finally:
                    db.close()
                _log(q_id, "INFO", "Query dihentikan: jadwal atau akses paket sudah tidak aktif.")
                _mark_worker(q_id, "stopped")
                return

            # ── Koordinasi bypass: semua query pakai turn yang sama ──
            # _global_turn[uid] hanya naik setelah SEMUA query aktif selesai 1 giliran.
            # _bypass_done[uid][turn] = jumlah query yang sudah selesai giliran ini.
            if owner_id is not None and cfg["type"] == "bypass":
                cur_turn = _get_global_wave_turn(owner_id, cfg["delay_sec"], q_id=q_id)
                attempted = await _post_once(cfg, cur_turn)
                if attempted and attempted not in (_INVALID_TOKEN, _ROUTE_BLOCKED):
                    try:
                        from sqlalchemy import text as _sql_text
                        with SessionLocal() as db:
                            db.execute(
                                _sql_text("UPDATE query_special_turn SET last_post_ts = :ts WHERE q_id = :qid"),
                                {"ts": time.time(), "qid": q_id},
                            )
                            db.commit()
                    except Exception:
                        pass
            else:
                cur_turn = 0
                attempted = await _post_once(cfg, cur_turn)

            if attempted == _ROUTE_BLOCKED:
                _log(q_id, "INFO", "Cloudflare / rute membatasi sementara; menunggu 60 detik sebelum mencoba lagi.")
                await asyncio.sleep(60)
                continue
            if attempted == _INVALID_TOKEN:
                db = SessionLocal()
                try:
                    q = db.get(Query, q_id)
                    if q:
                        q.status = "stopped"
                        db.commit()
                finally:
                    db.close()
                _log(q_id, "INFO", "Query dihentikan otomatis karena token tidak valid.")
                _mark_worker(q_id, "stopped")
                return
            _touch(q_id, turn=_global_turn.get(owner_id, 0) if owner_id else 0)
            _mark_worker(q_id, "running", clear_error=True)
        except asyncio.CancelledError:
            _mark_worker(q_id, "cancelled")
            raise
        except (CredentialError, ProxyConfigurationError):
            with SessionLocal() as db:
                q = db.get(Query, q_id)
                if q:
                    q.status = "stopped"
                    db.commit()
            _log(q_id, "ERROR", "Kredensial atau konfigurasi proxy tidak tersedia; query dihentikan.")
            _mark_worker(q_id, "stopped")
            return
        except Exception as e:
            log.exception("Worker error (query %s): %s", q_id, e)
            _log(q_id, "ERROR", "Worker error; detail sensitif disembunyikan.")
            _mark_worker(q_id, "error", "Worker error")
            await asyncio.sleep(10)
# ─────────────────────────── Gateway Manager ───────────────────────────
from app.discord_client import GatewayClient

_gateways: dict = {}  # Sole process-local Gateway registry.
_gateway_locks: dict = {}

def _load_acc_presence(acc_id: int):
    db = SessionLocal()
    try:
        a = db.get(Account, acc_id)
        if not a or a.deleted_at is not None or a.token_valid is False:
            return None
        owner = db.get(User, a.owner_id)
        license_row = db.query(UserLicense).filter_by(user_id=a.owner_id).first()
        rpc_allowed = bool(owner and not owner.is_suspended and (
            owner.is_admin or (license_row and license_row.allow_rpc and
                               (license_row.expires_at is None or license_row.expires_at > utcnow()))
        ))
        try:
            token = _dec_token(a.token_enc)
        except CredentialError:
            log.warning("Kredensial akun %s tidak dapat dibaca; gateway diblokir.", acc_id)
            return None
        from app.auto_reply import AutoReplySetting
        reply_setting = db.get(AutoReplySetting, acc_id)
        reply_allowed = bool(owner and not owner.is_suspended and (
            owner.is_admin or (license_row and license_row.allow_auto_reply and
                               (license_row.expires_at is None or license_row.expires_at > utcnow()))
        ))
        return {
            "credential_version": a.token_enc,
            "reply_enabled": bool(reply_allowed and reply_setting and reply_setting.enabled),
            "token": token,
            "proxy": effective_account_proxy(db, a),
            "status": a.discord_status or "online",
            "custom_text": a.discord_custom_text or "",
            "custom_emoji": a.discord_custom_emoji or "",
            "rpc_json": (a.rpc_json or "{}") if rpc_allowed else "{}",
            "keep_online": a.keep_online or 0,
        }
    finally:
        db.close()

def _build_activities(rpc_json: str) -> list:
    try:
        rpc = json.loads(rpc_json)
        if not rpc or not rpc.get("enabled"):
            return []
        act = {
            "type": rpc.get("type", 0),
            "name": rpc.get("name", ""),
        }
        if rpc.get("app_id"):
            act["application_id"] = rpc["app_id"]
        if rpc.get("details"):
            act["details"] = rpc["details"]
        if rpc.get("state"):
            act["state"] = rpc["state"]
        assets = {}
        if rpc.get("large_image"):
            assets["large_image"] = rpc["large_image"]
        if rpc.get("large_text"):
            assets["large_text"] = rpc["large_text"]
        if rpc.get("small_image"):
            assets["small_image"] = rpc["small_image"]
        if rpc.get("small_text"):
            assets["small_text"] = rpc["small_text"]
        if assets:
            act["assets"] = assets
        buttons = []
        if rpc.get("btn1_label") and rpc.get("btn1_url"):
            buttons.append({"label": rpc["btn1_label"], "url": rpc["btn1_url"]})
        if rpc.get("btn2_label") and rpc.get("btn2_url"):
            buttons.append({"label": rpc["btn2_label"], "url": rpc["btn2_url"]})
        if buttons:
            act["buttons"] = buttons
        if rpc.get("elapsed"):
            act["timestamps"] = {"start": int(time.time()) - rpc.get("elapsed_sec", 0)}
        return [act]
    except Exception:
        return []

def _mark_gateway_auth_failed(acc_id, credential_version):
    # A late failure from an old connection must not invalidate a replacement.
    with SessionLocal() as db:
        db.query(Account).filter(
            Account.id == acc_id, Account.token_enc == credential_version,
            Account.deleted_at.is_(None),
        ).update({Account.token_valid: False, Account.token_checked_at: utcnow()},
                 synchronize_session=False)
        db.commit()


async def _stop_registered_gateway(acc_id):
    gateway = _gateways.get(acc_id)
    if gateway:
        await gateway.stop()
        # Remove only after cleanup; another owner must not overlap the socket.
        _gateways.pop(acc_id, None)


async def reconcile_account_gateway(acc_id, one_shot=False):
    """The sole process-local owner of every account's Gateway connection."""
    lock = _gateway_locks.setdefault(acc_id, asyncio.Lock())
    async with lock:
        try:
            data = _load_acc_presence(acc_id)
        except ProxyConfigurationError:
            await _stop_registered_gateway(acc_id)
            raise
        if not data:
            await _stop_registered_gateway(acc_id)
            return None
        persistent = False
        if True:
            await _stop_registered_gateway(acc_id)
            return None
        signature = (data["token"], data["proxy"])
        gateway = _gateways.get(acc_id)
        if gateway and gateway._credential_signature != signature:
            await _stop_registered_gateway(acc_id)
            gateway = None
        configuration = tuple(data[k] for k in (
            "status", "custom_text", "custom_emoji", "rpc_json", "reply_enabled"))
        if gateway:
            gateway.reply_enabled = data["reply_enabled"]
            if gateway._configuration_signature != configuration:
                gateway.update_presence(data["status"], data["custom_text"], data["custom_emoji"],
                                        _build_activities(data["rpc_json"]))
                gateway._configuration_signature = configuration
                await gateway.send_presence()
            if not persistent:
                await _stop_registered_gateway(acc_id)
            # Do not restart a terminal or deliberately stopped connection here.
            return gateway
        from app.auto_reply import ReplyGateway
        gateway = ReplyGateway(acc_id, data["token"], data["proxy"])
        gateway.reply_enabled = data["reply_enabled"]
        gateway._credential_signature = signature
        gateway._configuration_signature = configuration
        gateway.on_auth_failure = lambda: _mark_gateway_auth_failed(acc_id, data["credential_version"])
        gateway.update_presence(data["status"], data["custom_text"], data["custom_emoji"],
                                _build_activities(data["rpc_json"]))
        _gateways[acc_id] = gateway
        log.info("LEPOST_DIAG gateway_owned account_id=%s gateway_id=%s transport=%s",
                 acc_id, getattr(gateway, 'gateway_id', 'mock'),
                 "proxy" if data["proxy"] else "direct")
        try:
            if persistent:
                await gateway.start()
            else:
                ready = await gateway.start_and_wait_ready(timeout=15)
                log.info("LEPOST_DIAG gateway_one_shot account_id=%s ready=%s", acc_id, ready)
                await _stop_registered_gateway(acc_id)
        except BaseException:
            await _stop_registered_gateway(acc_id)
            raise
        return gateway


async def sync_gateway_rpc_permissions():
    while True:
        for account_id in list(_gateways):
            try:
                await reconcile_account_gateway(account_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("LEPOST_DIAG gateway_sync_failed account_id=%s exception_type=%s",
                            account_id, type(exc).__name__)
        await asyncio.sleep(5)


async def start_gateway(acc_id: int):
    return await reconcile_account_gateway(acc_id, one_shot=True)


async def stop_gateway(acc_id: int, force=False):
    if not force:
        # Presence can be disabled while Auto Reply still needs the shared socket.
        return await reconcile_account_gateway(acc_id)
    async with _gateway_locks.setdefault(acc_id, asyncio.Lock()):
        await _stop_registered_gateway(acc_id)


async def restart_gateway(acc_id: int):
    return await reconcile_account_gateway(acc_id, one_shot=True)


async def start_all_gateways():
    with SessionLocal() as db:
        ids = [a.id for a in db.query(Account).filter(
            Account.keep_online == 1, Account.deleted_at.is_(None)).all()]
    for account_id in ids:
        try:
            await reconcile_account_gateway(account_id)
        except ProxyConfigurationError:
            # Fail this account closed without preventing the service from starting.
            log.warning("LEPOST_DIAG gateway_proxy_blocked account_id=%s", account_id)


async def stop_all_gateways():
    for account_id in list(_gateways):
        await stop_gateway(account_id, force=True)
