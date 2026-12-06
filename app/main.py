import asyncio
import logging
import random
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import router, _ensure_extra_tables, UserBroadcast
from app.auto_reply import router as auto_reply_router, auto_reply_manager
from app.auth import hash_pw
from app.discord_oauth import router as discord_oauth_router
from app.models import init_db, SessionLocal, User, Query, Log, UserLicense, LoginAttempt, utcnow, Account, effective_account_proxy
from app.worker import run_query_loop, start_all_gateways, sync_gateway_rpc_permissions
from config import BASE_DIR, ADMIN_PASSWORD, TOKEN_ENC_KEY

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("autopost")

STATIC_DIR = BASE_DIR / "static"
LOG_KEEP_DAYS = 30


def _prune_logs():
    db = SessionLocal()
    try:
        cutoff = utcnow() - timedelta(days=LOG_KEEP_DAYS)
        db.query(Log).filter(Log.created_at < cutoff).delete()
        db.query(LoginAttempt).filter(
            LoginAttempt.updated_at < cutoff,
            (LoginAttempt.locked_until.is_(None) | (LoginAttempt.locked_until < utcnow())),
        ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()



THREE_DAYS = 3 * 24 * 3600  # detik


async def expiry_notify_loop():
    """Tiap 1 jam cek user yang lisensinya <= 3 hari -> buat UserBroadcast kalau belum ada."""
    while True:
        await asyncio.sleep(3600)  # tunggu 1 jam pertama biar startup bersih
        db = SessionLocal()
        try:
            from app.models import utcnow as _utcnow
            now = _utcnow()
            # Ambil semua user_licenses yang hampir habis
            uls = db.query(UserLicense).filter(
                UserLicense.expires_at.isnot(None)
            ).all()
            # Cek sudah ada notif aktif atau sudah dikirimi notif dalam 24 jam terakhir
            from sqlalchemy import or_
            for ul in uls:
                secs = (ul.expires_at - now).total_seconds()
                if secs <= 0 or secs > THREE_DAYS:
                    continue
                days_left = int(secs // 86400) + 1
                existing = db.query(UserBroadcast).filter(
                    UserBroadcast.user_id == ul.user_id,
                    or_(
                        UserBroadcast.dismissed == False,
                        UserBroadcast.created_at >= now - timedelta(hours=24)
                    )
                ).first()
                if existing:
                    continue
                msg = (
                    f"⚠️ Lisensi kamu akan habis dalam {days_left} hari! "
                    f"Segera perpanjang agar akun tetap aktif."
                )
                db.add(UserBroadcast(
                    user_id=ul.user_id,
                    message=msg,
                    type="warn",
                ))
            db.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("expiry_notify_loop error")
        finally:
            db.close()


async def manager_loop(app: FastAPI):
    """Tiap 5 detik: nyalain worker buat query 'active', matiin worker buat yang udah stop/kehapus."""
    from app.worker import _bypass_total, _bp_lock, _bypass_pending, _global_turn, _mark_scheduler
    from app.models import Account
    import json as _json
    tick = 0
    _mark_scheduler("starting")
    while True:
        _mark_scheduler("running")
        db = SessionLocal()
        try:
            active_qs = db.query(Query).filter_by(status="active").all()
            active_ids = {q.id for q in active_qs}
            tasks = app.state.tasks
            new_qids = [qid for qid in active_ids if tasks.get(qid) is None or tasks[qid].done()]
            for i, qid in enumerate(new_qids):
                if i > 0:
                    _mark_scheduler("running")
                    await asyncio.sleep(random.uniform(5, 10))  # stagger 5-10 detik per worker
                tasks[qid] = asyncio.create_task(run_query_loop(qid))
            for qid in list(tasks.keys()):
                if qid not in active_ids:
                    tasks[qid].cancel()
                    del tasks[qid]

            # Update _bypass_total: hitung query bypass aktif per owner_id
            owner_bypass_count: dict = {}
            for q in active_qs:
                if q.query_type != "bypass":
                    continue
                try:
                    targets = _json.loads(q.bypass_data or "[]")
                except Exception:
                    targets = []
                if not targets:
                    continue
                acc = db.get(Account, targets[0].get("account_id"))
                if not acc:
                    continue
                uid = acc.owner_id
                owner_bypass_count[uid] = owner_bypass_count.get(uid, 0) + 1
            for uid, cnt in owner_bypass_count.items():
                _bypass_total[uid] = cnt
            # Bersihkan owner yang sudah tidak punya query bypass aktif
            for uid in list(_bypass_total.keys()):
                if uid not in owner_bypass_count:
                    del _bypass_total[uid]
            if tick % 720 == 0:  # ~tiap 1 jam
                _prune_logs()
            _mark_scheduler("running", clear_error=True)
        except asyncio.CancelledError:
            _mark_scheduler("stopped")
            raise
        except Exception as e:
            log.exception("manager_loop error")
            _mark_scheduler("error", str(e))
        finally:
            db.close()
        tick += 1
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _ensure_extra_tables()
    db = SessionLocal()
    try:
        if not db.query(User).filter_by(username="admin").first():
            db.add(User(username="admin", password_hash=hash_pw(ADMIN_PASSWORD), is_admin=True))
            db.commit()
            if ADMIN_PASSWORD == "admin123":
                log.warning("Login awal admin/admin123 -> GANTI! (set env ADMIN_PASSWORD sebelum run pertama)")
    finally:
        db.close()

    app.state.tasks = {}
    m_task = asyncio.create_task(manager_loop(app))
    n_task = asyncio.create_task(expiry_notify_loop())
    # Migrasi otomatis kolom baru
    from sqlalchemy import text
    from app.models import engine
    with engine.connect() as _conn:
        for _col, _typ in [("dc_id", "VARCHAR(32) DEFAULT ''"), ("dc_avatar", "VARCHAR(128) DEFAULT ''")]:
            try:
                _conn.execute(text(f"ALTER TABLE accounts ADD COLUMN IF NOT EXISTS {_col} {_typ}"))
                _conn.commit()
            except Exception:
                _conn.rollback()
        
        # Migrasi ChannelState: per-channel → per-account+channel
        try:
            # Cek apakah tabel lama masih pakai struktur lama (channel_id primary key)
            # PostgreSQL pakai information_schema, SQLite pakai PRAGMA
            if 'postgresql' in str(engine.url):
                # PostgreSQL
                result = _conn.execute(text("""
                    SELECT column_name 
                    FROM information_schema.columns 
                    WHERE table_name = 'channel_state'
                """)).fetchall()
                cols = {row[0] for row in result}
            else:
                # SQLite
                result = _conn.execute(text("PRAGMA table_info(channel_state)")).fetchall()
                cols = {row[1] for row in result}
            
            # Kalau belum ada kolom account_id atau id, berarti masih struktur lama
            if 'account_id' not in cols or 'id' not in cols:
                log.info("🔄 Migrasi ChannelState: per-channel → per-account+channel")
                _conn.execute(text("DROP TABLE IF EXISTS channel_state_old"))
                _conn.execute(text("ALTER TABLE channel_state RENAME TO channel_state_old"))
                
                if 'postgresql' in str(engine.url):
                    # PostgreSQL
                    _conn.execute(text("""
                        CREATE TABLE channel_state (
                            id SERIAL PRIMARY KEY,
                            account_id INTEGER NOT NULL,
                            channel_id VARCHAR(32) NOT NULL,
                            next_allowed_at TIMESTAMP,
                            UNIQUE(account_id, channel_id)
                        )
                    """))
                else:
                    # SQLite
                    _conn.execute(text("""
                        CREATE TABLE channel_state (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            account_id INTEGER NOT NULL,
                            channel_id VARCHAR(32) NOT NULL,
                            next_allowed_at DATETIME,
                            UNIQUE(account_id, channel_id)
                        )
                    """))
                
                _conn.execute(text("CREATE INDEX ix_channel_state_account_id ON channel_state (account_id)"))
                _conn.execute(text("CREATE INDEX ix_channel_state_channel_id ON channel_state (channel_id)"))
                _conn.execute(text("DROP TABLE channel_state_old"))
                _conn.commit()
                log.info("✅ Migrasi ChannelState selesai!")
            else:
                log.info("✅ ChannelState sudah struktur baru (per-account+channel)")
        except Exception as _e:
            log.warning("Migrasi ChannelState error (mungkin sudah di-migrate): %s", _e)
            _conn.rollback()
    # Backfill dc_id + dc_avatar untuk akun lama
    try:
        from app.models import SessionLocal as _SL, Account
        from app.discord_client import Discord
        from app.api import _dec_token as _dec
        _db = _SL()
        _accs = _db.query(Account).filter((Account.dc_id == None) | (Account.dc_id == "")).all()
        for _a in _accs:
            try:
                _tok = _dec(_a.token_enc)
                async with Discord(_tok, effective_account_proxy(_db, _a)) as _dc:
                    _r = await _dc.me()
                if "id" in _r:
                    _a.dc_id = str(_r["id"])
                    _a.dc_avatar = _r.get("avatar", "") or ""
                    _a.discord_username = _r.get("username", _a.discord_username)
            except Exception as _e:
                log.warning("Backfill avatar acc %s: %s", _a.id, _e)
        _db.commit()
        _db.close()
        log.info("Backfill avatar selesai untuk %d akun", len(_accs))
    except Exception as _e:
        log.warning("Backfill avatar error: %s", _e)
    
    # Auto re-encrypt plaintext tokens
    try:
        from cryptography.fernet import Fernet
        _fernet = Fernet(TOKEN_ENC_KEY)
        _db = SessionLocal()
        _accs = _db.query(Account).all()
        _plaintext_count = 0
        for _a in _accs:
            try:
                # Coba decrypt, kalau gagal berarti plaintext
                _fernet.decrypt(_a.token_enc.encode()).decode()
            except Exception:
                # Token plaintext, re-encrypt
                _a.token_enc = _fernet.encrypt(_a.token_enc.encode()).decode()
                _plaintext_count += 1
        if _plaintext_count > 0:
            _db.commit()
            log.info("🔐 Auto re-encrypted %d plaintext tokens", _plaintext_count)
        else:
            log.info("✅ Semua token sudah encrypted")
        _db.close()
    except Exception as _e:
        log.warning("Auto re-encrypt tokens error: %s", _e)
    
    await start_all_gateways()
    reply_task = asyncio.create_task(auto_reply_manager())
    rpc_permission_task = asyncio.create_task(sync_gateway_rpc_permissions())
    try:
        yield
    finally:
        reply_task.cancel()
        rpc_permission_task.cancel()
        m_task.cancel()
        n_task.cancel()
        for t in app.state.tasks.values():
            t.cancel()
        await asyncio.gather(reply_task, rpc_permission_task, m_task, n_task, *app.state.tasks.values(), return_exceptions=True)


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def check_ip_blacklist(request, call_next):
    from app.api import _blacklist_cache, _blacklist_loaded, _load_blacklist
    # Uvicorn resolves forwarded addresses only from configured trusted proxies.
    ip = request.client.host if request.client else "unknown"
    if not _blacklist_loaded:
        db = SessionLocal()
        try:
            _load_blacklist(db)
        finally:
            db.close()
    if ip in _blacklist_cache:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=403, content={"detail": "Akses ditolak."})
    return await call_next(request)

@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; img-src 'self' data: https://cdn.discordapp.com https://media.discordapp.net; font-src 'self' data: https://fonts.gstatic.com;"
    return response

app.include_router(router, prefix="/api")
app.include_router(discord_oauth_router, prefix="/api")
app.include_router(auto_reply_router, prefix="/api")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok", "app": "Lepost"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC_DIR / "favicon.ico", media_type="image/x-icon")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/{path:path}", include_in_schema=False)
def spa_fallback(path: str):
    """Catch-all untuk SPA history routing: /dashboard, /posts, dll → index.html."""
    # Jangan tangkap route API atau static
    if path.startswith("api/") or path.startswith("static/") or path == "health":
        from fastapi.responses import Response
        return Response(status_code=404)
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
