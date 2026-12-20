"""
api.py — LePost backend (merged)
Semua endpoint dari source_lama + endpoint baru untuk ui_baru:
  /me, /public, /signup, /redeem, /admin/*, /admin/broadcast
"""
import asyncio
import hashlib
import json
import os
import re
import ipaddress
import logging
import math
import hmac
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import Request, APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, validator
from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text, ForeignKey, text, or_, func
from sqlalchemy.orm import Session

from cryptography.fernet import Fernet

from app.auth import current_user, hash_pw
from app.discord_client import Discord, is_credential_rejection
from app.credentials import CredentialError, decrypt_credential
from app.token_diagnostics import token_reference, trace_token
from app.models import User, Account, Query, Log, UserLicense, SupportTicket, SupportMessage, AuditLog, AdminStaff, AdminNote, LoginAttempt, get_db, utcnow, Base, engine, SessionLocal, effective_account_proxy
from config import TOKEN_ENC_KEY

_fernet = Fernet(TOKEN_ENC_KEY)


def _enc_token(raw: str) -> str:
    """Enkripsi Discord token sebelum disimpan ke DB."""
    return _fernet.encrypt(raw.encode()).decode()


def _dec_token(enc: str) -> str:
    try:
        return decrypt_credential(enc)
    except CredentialError:
        raise HTTPException(409, "Kredensial tersimpan tidak dapat dibaca. Hubungi admin.") from None


log = logging.getLogger("autopost.api")
router = APIRouter()


def _trace_saved_token(account: Account, token: str, origin: str):
    try:
        persisted = _fernet.decrypt(account.token_enc.encode()).decode()
        trace_token(token, 'saved', origin=origin, account_id=account.id, source='storage',
                    stored_match=hmac.compare_digest(persisted.encode(), token.encode()),
                    stored_reference=token_reference(persisted))
    except Exception:
        trace_token(token, 'saved', origin=origin, source='storage')


# ─────────────────────────── extra models (untuk fitur baru) ───────────────────────────
class License(Base):
    """Tabel lisensi key pengguna."""
    __tablename__ = "licenses"
    id = Column(Integer, primary_key=True)
    key = Column(String(64), unique=True, index=True)
    days = Column(Integer, default=30)
    max_accounts = Column(Integer, default=1)   # 0 = tidak terbatas
    max_queries = Column(Integer, default=5)   # 0 = tidak terbatas
    allow_bypass = Column(Boolean, default=False)
    allow_dashboard = Column(Boolean, default=False)
    allow_proxy = Column(Boolean, default=False)
    allow_rpc = Column(Boolean, default=False)
    allow_auto_reply = Column(Boolean, default=False)
    note = Column(String(64), default="")
    used_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    used_at = Column(DateTime, nullable=True)



class Broadcast(Base):
    """Pesan broadcast global dari admin."""
    __tablename__ = "broadcasts"
    id = Column(Integer, primary_key=True)
    message = Column(Text, default="")
    type = Column(String(16), default="info")  # info | warn | danger
    created_at = Column(DateTime, default=utcnow)





class IPBlacklist(Base):
    __tablename__ = "ip_blacklist"
    id = Column(Integer, primary_key=True)
    ip = Column(String, unique=True, nullable=False)
    reason = Column(String, default="")
    created_at = Column(DateTime, default=datetime.utcnow)

class UserBroadcast(Base):
    """Notif broadcast khusus per user (misal: H-3 lisensi habis)."""
    __tablename__ = "user_broadcasts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    message = Column(Text, default="")
    type = Column(String(16), default="warn")  # info | warn | danger
    created_at = Column(DateTime, default=utcnow)
    dismissed = Column(Boolean, default=False)

def _ensure_extra_tables():
    """Buat tabel extra kalau belum ada (safe, tidak drop tabel lama)."""
    Base.metadata.create_all(engine, tables=[
        License.__table__,
        Broadcast.__table__,
        UserBroadcast.__table__,
        IPBlacklist.__table__,
    ])
    # Migrasi kolom baru (safe: skip kalau sudah ada)
    with engine.connect() as conn:
        try:
            conn.execute(text("ALTER TABLE queries ADD COLUMN delay_random_min INTEGER DEFAULT 0"))
            conn.commit()
        except Exception:
            pass




# ─────────────────────────── helpers ───────────────────────────
def _write_audit(
    db: Session,
    actor: User,
    action: str,
    target_type: str = "",
    target_id: Optional[int] = None,
    details: Optional[dict] = None,
    request: Optional[Request] = None,
):
    """Add a structured audit event to the same DB transaction as the action."""
    ip = ""
    if request is not None:
        ip = _client_ip(request)
    db.add(AuditLog(
        actor_id=actor.id,
        action=action[:64],
        target_type=target_type[:32],
        target_id=target_id,
        ip_address=ip,
        details_json=json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")),
    ))


def _dump(m, **kw):
    return m.model_dump(**kw) if hasattr(m, "model_dump") else m.dict(**kw)


def _check_channel(cid: str):
    if not re.match(ID_RE, cid or ""):
        raise HTTPException(400, "Channel ID ga valid, pilih channel dulu")


PROXY_RE = re.compile(r"^(socks5h?|socks4a?|https?)://\S+$", re.I)
ID_RE = r"^\d{5,25}$"


def _iso(dt) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _owned_ids(db: Session, user: User) -> set:
    return {i for (i,) in db.query(Account.id).filter(Account.owner_id == user.id).all()}


def _q_acc_ids(q: Query) -> set:
    try:
        return {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]")}
    except (ValueError, KeyError, TypeError):
        return set()


def _owns_query(q: Query, owned: set) -> bool:
    target_ids = _q_acc_ids(q)
    return bool(target_ids) and target_ids.issubset(owned)


def _visible_queries(db: Session, user: User) -> List[Query]:
    owned = _owned_ids(db, user)
    return [q for q in db.query(Query).order_by(Query.id).all() if _owns_query(q, owned)]


def _get_query(db: Session, qid: int, user: User) -> Query:
    q = db.get(Query, qid)
    if not q or not _owns_query(q, _owned_ids(db, user)):
        raise HTTPException(404, "Query ga ketemu")
    return q


def _get_account(db: Session, aid: int, user: User) -> Account:
    acc = db.get(Account, aid)
    if not acc or acc.owner_id != user.id or acc.deleted_at is not None:
        raise HTTPException(404, "Akun ga ketemu")
    return acc


def _check_targets(db: Session, user: User, targets):
    if not targets:
        raise HTTPException(400, "Pilih minimal 1 akun")
    owned = {aid for aid, in db.query(Account.id).filter(Account.owner_id == user.id, Account.deleted_at.is_(None)).all()}
    for t in targets:
        if t.account_id not in owned:
            archived = db.query(Account.id).filter(Account.id == t.account_id, Account.owner_id == user.id, Account.deleted_at.isnot(None)).first()
            if archived:
                raise HTTPException(403, "Akun sudah dihapus. Pilih akun pengganti lewat Edit.")
            raise HTTPException(403, f"Akun ID {t.account_id} bukan punyamu")


def _check_webhook(url: str):
    if url and not url.startswith((
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
        "https://canary.discord.com/api/webhooks/",
        "https://ptb.discord.com/api/webhooks/",
    )):
        raise HTTPException(400, "Webhook harus URL webhook Discord")


def _q_out(q: Query, accounts: dict) -> dict:
    try:
        bypass_data = json.loads(q.bypass_data or "[]")
    except (ValueError, TypeError):
        bypass_data = []
    removed = []
    active = []
    for target in bypass_data:
        account = accounts.get(target.get('account_id'))
        if account and account.deleted_at is not None:
            removed.append({**target, 'label': account.label})
        else:
            active.append(target)
    bypass_data = active
    try:
        embed = json.loads(q.embed_json or "{}")
        if not isinstance(embed, dict):
            embed = {}
    except (ValueError, TypeError):
        embed = {}
    return {
        "id": q.id, "query_type": q.query_type,
        "bypass_data": bypass_data, "removed_accounts": removed,
        "can_start": len({target.get("account_id") for target in bypass_data}) >= (2 if q.query_type == "bypass" else 1),
        "guild_id": q.guild_id or "", "channel_id": q.channel_id,
        "channel_name": q.channel_name, "content": q.content,
        "embed": embed,
        "webhook_url": q.webhook_url or "",
        "status": q.status, "delay_min": q.delay_min, "delay_random_min": q.delay_random_min or 0,
        "typing_sim": bool(getattr(q, "typing_sim", False)),
        "last_run": _iso(q.last_run),
    }


def _discord_fail(res: dict, what: str):
    status = res.get("error")
    raise HTTPException(400, f"{what}: request gagal ({status})")


def _get_ul(db: Session, uid: int) -> Optional[UserLicense]:
    return db.query(UserLicense).filter_by(user_id=uid).first()


def _lock_license(db: Session, user: User) -> Optional[UserLicense]:
    """Serialize quota checks with account deletion and license updates until commit."""
    if db.get_bind().dialect.name == 'sqlite':
        # SQLite ignores SELECT FOR UPDATE; a no-op write acquires its write lock.
        db.query(UserLicense).filter_by(user_id=user.id).update(
            {UserLicense.user_id: UserLicense.user_id}, synchronize_session=False
        )
    return (db.query(UserLicense).filter_by(user_id=user.id)
            .populate_existing().with_for_update().first())


def _lock_active_license(db: Session, user: User) -> UserLicense:
    license_row = _lock_license(db, user)
    if license_row is None:
        raise HTTPException(403, "Kamu belum punya lisensi aktif. Hubungi admin.")
    if _is_expired(license_row):
        raise HTTPException(403, "Masa aktif lisensi kamu sudah habis. Perpanjang dulu.")
    return license_row


def _seconds_left(ul: Optional[UserLicense]) -> Optional[int]:
    if ul is None or ul.expires_at is None:
        return None
    delta = (ul.expires_at - utcnow()).total_seconds()
    return max(0, int(delta))


def _is_expired(ul: Optional[UserLicense]) -> bool:
    sec = _seconds_left(ul)
    return sec is not None and sec <= 0


def _user_account_count(db: Session, uid: int) -> int:
    return db.query(Account).filter(Account.owner_id == uid, Account.deleted_at.is_(None)).count()


def _user_query_count(db: Session, uid: int) -> int:
    """Jumlah total query milik user."""
    acc_ids = {i for (i,) in db.query(Account.id).filter(Account.owner_id == uid).all()}
    if not acc_ids:
        return 0
    count = 0
    for q in db.query(Query.bypass_data).all():
        try:
            q_acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]")}
        except (ValueError, KeyError, TypeError):
            q_acc_ids = set()
        if q_acc_ids & acc_ids:
            count += 1
    return count


def _require_active_license(db: Session, user: User):
    """Raise 403 kalau user (non-admin) lisensinya sudah expired atau belum punya lisensi."""
    if user.is_admin:
        return
    ul = _get_ul(db, user.id)
    if ul is None:
        raise HTTPException(403, "Kamu belum punya lisensi aktif. Hubungi admin.")
    if _is_expired(ul):
        raise HTTPException(403, "Masa aktif lisensi kamu sudah habis. Perpanjang dulu.")


def _require_dashboard_access(db: Session, user: User):
    # Dashboard is included in every package.
    _require_active_license(db, user)


def _require_feature(db: Session, user: User, feature: str):
    _require_active_license(db, user)
    if not user.is_admin:
        license_row = _get_ul(db, user.id)
        if not getattr(license_row, feature, False):
            raise HTTPException(403, "Fitur belum termasuk paket. Hubungi owner untuk upgrade.")


def _user_out(u: User, db: Session) -> dict:
    from app.discord_oauth import DiscordIdentity, UserPlan
    plan = db.get(UserPlan, u.id)
    identity = db.query(DiscordIdentity).filter_by(user_id=u.id).first()
    ul = _get_ul(db, u.id)
    sec = _seconds_left(ul)
    return {
        "id": u.id,
        "username": u.username,
        "discord_name": identity.display_name if identity else "",
        "discord_id": identity.discord_id if identity else "",
        "discord_avatar": identity.avatar if identity else "",
        "is_admin": u.is_admin,
        "has_license": ul is not None,
        "plan_name": plan.name if plan and ul else "",
        "expired": _is_expired(ul),
        "seconds_left": sec,
        "expires_at": _iso(ul.expires_at) if ul else None,
        "max_accounts": ul.max_accounts if ul else 1,
        "max_queries": ul.max_queries if ul else 5,
        "allow_bypass": ul.allow_bypass if ul else False,
        "allow_dashboard": True,
        "allow_proxy": getattr(ul, "allow_proxy", False) if ul else False,
        "allow_rpc": getattr(ul, "allow_rpc", False) if ul else False,
        "allow_auto_reply": getattr(ul, "allow_auto_reply", False) if ul else False,

        "accounts": _user_account_count(db, u.id),
        "queries": _user_query_count(db, u.id),
        "is_suspended": u.is_suspended,
    }


# ─────────────────────────── schemas ───────────────────────────
class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6, max_length=128)



    @validator('username')
    def username_valid(cls, v):
        import re
        v = v.strip()
        if not re.match(r'^[a-zA-Z0-9_]+$', v):
            raise ValueError('Username hanya boleh huruf, angka, dan underscore')
        return v

class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class SignupIn(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    key: str = Field(min_length=4, max_length=64)

    @validator('username')
    def username_has_no_spaces(cls, value):
        if any(character.isspace() for character in value):
            raise ValueError('Username tidak boleh mengandung spasi')
        return value


class RedeemIn(BaseModel):
    key: str


class AccountIn(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    token: str = Field(min_length=10)
    proxy: str = ""


class TargetIn(BaseModel):
    account_id: int
    content: str = ""


class QueryIn(BaseModel):
    query_type: Literal["auto", "bypass"] = "auto"
    bypass_data: List[TargetIn] = []
    guild_id: str = ""
    channel_id: str
    channel_name: str = Field(default="", max_length=128)
    content: str = ""
    embed: Dict[str, Any] = {}
    webhook_url: str = ""
    delay_min: int = Field(default=5, ge=1, le=60 * 24 * 7)
    delay_random_min: int = Field(default=0, ge=0, le=60)
    typing_sim: bool = False


class QueryPatch(BaseModel):
    status: Optional[Literal["active", "stopped"]] = None
    bypass_data: Optional[List[TargetIn]] = None
    guild_id: Optional[str] = None
    channel_id: Optional[str] = None
    channel_name: Optional[str] = Field(default=None, max_length=128)
    content: Optional[str] = None
    embed: Optional[Dict[str, Any]] = None
    webhook_url: Optional[str] = None
    delay_min: Optional[int] = Field(default=None, ge=1, le=60 * 24 * 7)
    delay_random_min: Optional[int] = Field(default=None, ge=0, le=60)
    typing_sim: Optional[bool] = None


class KeyIn(BaseModel):
    plan_name: Optional[Literal["starter", "pro", "business"]] = None
    days: int = Field(default=30, ge=1, le=3650)
    count: int = Field(default=1, ge=1, le=100)
    max_accounts: int = Field(default=1, ge=0)
    max_queries: int = Field(default=5, ge=0)
    allow_bypass: bool = False
    allow_dashboard: bool = True
    allow_proxy: bool = False
    allow_rpc: bool = False
    allow_auto_reply: bool = False
    note: str = Field(default="", max_length=64)


class AdminNoteIn(BaseModel):
    note: str = Field(min_length=1, max_length=2000)


class StaffCreateIn(BaseModel):
    user_id: int
    role: Literal["admin", "support", "analyst"]


class BulkUserAction(BaseModel):
    ids: list[int]
    action: Literal["suspend", "activate", "stop_queries"]


class SupportTicketIn(BaseModel):
    subject: str = Field(min_length=4, max_length=120)
    message: str = Field(min_length=1, max_length=3000)


class SupportMessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    internal: bool = False


class SupportTicketPatch(BaseModel):
    status: Optional[Literal["open", "in_progress", "resolved", "closed"]] = None
    priority: Optional[Literal["low", "normal", "high", "urgent"]] = None


class UserPatch(BaseModel):
    plan_name: Optional[Literal["starter", "pro", "business"]] = None
    add_days: Optional[int] = None
    new_password: Optional[str] = Field(default=None, min_length=6)
    max_accounts: Optional[int] = Field(default=None, ge=0)
    max_queries: Optional[int] = Field(default=None, ge=0)
    allow_bypass: Optional[bool] = None
    allow_dashboard: Optional[bool] = None
    allow_proxy: Optional[bool] = None
    allow_rpc: Optional[bool] = None
    allow_auto_reply: Optional[bool] = None


class BroadcastIn(BaseModel):
    message: str = Field(min_length=1, max_length=500)
    type: Literal["info", "warn", "danger"] = "info"


# ─────────────────────────── public ───────────────────────────
@router.get("/public")
def public_config():
    """Kontak owner dari env, tampil di halaman landing dan redeem."""
    return {
        "wa": os.getenv("OWNER_WA", ""),
        "telegram": os.getenv("OWNER_TELEGRAM", ""),
        "discord": os.getenv("OWNER_DISCORD", ""),
    }


# ─────────────────────────── auth ───────────────────────────
@router.post("/register")
def register(inp: RegisterIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Daftarkan user baru (hanya admin)."""
    if not user.is_admin:
        raise HTTPException(403, "Cuma admin yang bisa bikin user")
    if db.query(User).filter_by(username=inp.username).first():
        raise HTTPException(400, "Username sudah dipakai")
    db.add(User(username=inp.username, password_hash=hash_pw(inp.password)))
    db.commit()
    return {"ok": True}


@router.post("/signup")
def signup():
    """Legacy username signup is retired; existing password logins remain available."""
    raise HTTPException(410, "Pendaftaran akun baru menggunakan Discord. Masukkan key setelah masuk.")





# === IP BLACKLIST CACHE ===
_blacklist_cache: set = set()
_blacklist_loaded = False

def _load_blacklist(db: Session):
    global _blacklist_cache, _blacklist_loaded
    rows = db.query(IPBlacklist.ip).all()
    _blacklist_cache = {r.ip for r in rows}
    _blacklist_loaded = True

# === PERSISTENT LOGIN RATE LIMIT ===
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW = 300
RATE_LIMIT_LOCKOUT = 300
AUTO_BAN_LOCKOUT_THRESHOLD = 3


def _client_ip(request: Request) -> str:
    # Use the client address resolved by the ASGI server's trusted proxy handling.
    # Do not trust arbitrary X-Forwarded-For headers from the public request.
    return (request.client.host if request.client else "unknown")[:45]


def check_rate_limit(ip: str, db: Session = None):
    owns_session = db is None
    session = db or SessionLocal()
    now = utcnow()
    try:
        entry = session.query(LoginAttempt).filter_by(ip_address=ip).with_for_update().first()
        if not entry:
            return
        if entry.locked_until and now < entry.locked_until:
            remaining = math.ceil((entry.locked_until - now).total_seconds() / 60)
            raise HTTPException(status_code=429, detail=f"Terlalu banyak percobaan. Coba lagi dalam {remaining} menit.")
        if (now - entry.first_attempt).total_seconds() > RATE_LIMIT_WINDOW:
            entry.count = 0
            entry.first_attempt = now
            entry.locked_until = None
            entry.updated_at = now
            session.commit()
    finally:
        if owns_session:
            session.close()


def _auto_ban_ip(ip: str, session: Session):
    """Persist an IP blacklist entry after repeated lockouts."""
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return
    existing = session.query(IPBlacklist).filter_by(ip=ip).first()
    if not existing:
        session.add(IPBlacklist(ip=ip, reason="Auto-ban: too many failed logins"))
        session.flush()
        _blacklist_cache.add(ip)


def record_failed_login(ip: str, db: Session = None):
    owns_session = db is None
    session = db or SessionLocal()
    now = utcnow()
    try:
        entry = session.query(LoginAttempt).filter_by(ip_address=ip).with_for_update().first()
        if entry is None:
            entry = LoginAttempt(
                ip_address=ip,
                count=0,
                first_attempt=now,
                lockout_count=0,
                updated_at=now,
            )
            session.add(entry)
            session.flush()
        elif (now - entry.first_attempt).total_seconds() > RATE_LIMIT_WINDOW:
            entry.count = 0
            entry.first_attempt = now
            entry.locked_until = None

        entry.count += 1
        entry.updated_at = now
        if entry.count >= RATE_LIMIT_MAX:
            entry.locked_until = now + timedelta(seconds=RATE_LIMIT_LOCKOUT)
            entry.lockout_count += 1
            if entry.lockout_count >= AUTO_BAN_LOCKOUT_THRESHOLD:
                _auto_ban_ip(ip, session)
        session.commit()
    finally:
        if owns_session:
            session.close()


def reset_rate_limit(ip: str, db: Session = None):
    owns_session = db is None
    session = db or SessionLocal()
    try:
        session.query(LoginAttempt).filter_by(ip_address=ip).delete(synchronize_session=False)
        session.commit()
    finally:
        if owns_session:
            session.close()


@router.post("/login")
def login(request: Request, inp: LoginIn, db: Session = Depends(get_db)):
    raise HTTPException(410, "Masuk sekarang menggunakan Discord.")


@router.get("/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Profil user saat ini termasuk sisa masa aktif, limit, dan staff permissions."""
    result = _user_out(user, db)
    role = _staff_role(db, user)
    result["admin_role"] = role or "customer"
    result["admin_permissions"] = sorted(STAFF_ROLE_PERMISSIONS.get(role or "", set()))
    result["is_staff"] = bool(role and role != "owner")
    result["can_access_admin"] = bool(user.is_admin or role is not None)
    return result


@router.post("/redeem")
def redeem(inp: RedeemIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    raise HTTPException(410, "Aktivasi dan perpanjangan paket melalui ticket Discord LePost.")


def _ticket_summary(db: Session, ticket: SupportTicket, include_internal: bool = False) -> dict:
    user = db.get(User, ticket.user_id) if ticket.user_id else None
    messages_query = db.query(SupportMessage).filter_by(ticket_id=ticket.id)
    if not include_internal:
        messages_query = messages_query.filter_by(is_internal=False)
    messages = messages_query.order_by(SupportMessage.created_at.asc()).all()
    last = messages[-1] if messages else None
    return {
        "id": ticket.id,
        "user_id": ticket.user_id,
        "username": user.username if user else "User dihapus",
        "subject": ticket.subject,
        "status": ticket.status,
        "priority": ticket.priority,
        "created_at": _iso(ticket.created_at),
        "updated_at": _iso(ticket.updated_at),
        "message_count": len(messages),
        "last_message": (last.message[:180] if last else ""),
    }


@router.get("/support/tickets")
def list_support_tickets(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.is_admin or _staff_has_permission(db, user, "support.manage"):
        raise HTTPException(403, "Gunakan panel support admin.")
    tickets = (
        db.query(SupportTicket)
        .filter(SupportTicket.user_id == user.id)
        .order_by(SupportTicket.updated_at.desc(), SupportTicket.id.desc())
        .limit(100)
        .all()
    )
    return [_ticket_summary(db, ticket) for ticket in tickets]


@router.post("/support/tickets")
def create_support_ticket(inp: SupportTicketIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.is_admin or _staff_has_permission(db, user, "support.manage"):
        raise HTTPException(403, "Admin tidak dapat membuat tiket pelanggan.")
    subject = inp.subject.strip()
    message = inp.message.strip()
    if not subject or not message:
        raise HTTPException(400, "Subjek dan pesan wajib diisi.")
    ticket = SupportTicket(user_id=user.id, subject=subject, status="open", priority="normal")
    db.add(ticket)
    db.flush()
    db.add(SupportMessage(ticket_id=ticket.id, sender_id=user.id, message=message, is_internal=False))
    _write_audit(db, user, "support_ticket_created", "support_ticket", ticket.id, {"subject": subject}, request)
    db.commit()
    return {"ok": True, "ticket": _ticket_summary(db, ticket)}


@router.get("/support/tickets/{ticket_id}")
def get_support_ticket(ticket_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = db.get(SupportTicket, ticket_id)
    can_manage_support = user.is_admin or _staff_has_permission(db, user, "support.manage")
    if not ticket or (not can_manage_support and ticket.user_id != user.id):
        raise HTTPException(404, "Tiket tidak ditemukan.")
    include_internal = can_manage_support
    messages_query = db.query(SupportMessage).filter_by(ticket_id=ticket.id)
    if not include_internal:
        messages_query = messages_query.filter_by(is_internal=False)
    messages = messages_query.order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc()).all()
    summary = _ticket_summary(db, ticket, include_internal=include_internal)
    summary["messages"] = []
    for item in messages:
        sender = db.get(User, item.sender_id) if item.sender_id else None
        summary["messages"].append({
            "id": item.id,
            "sender_id": item.sender_id,
            "sender": sender.username if sender else "User dihapus",
            "message": item.message,
            "internal": item.is_internal,
            "created_at": _iso(item.created_at),
        })
    return summary


@router.post("/support/tickets/{ticket_id}/messages")
def reply_support_ticket(ticket_id: int, inp: SupportMessageIn, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = db.get(SupportTicket, ticket_id)
    can_manage_support = user.is_admin or _staff_has_permission(db, user, "support.manage")
    if not ticket or (not can_manage_support and ticket.user_id != user.id):
        raise HTTPException(404, "Tiket tidak ditemukan.")
    message = inp.message.strip()
    if not message:
        raise HTTPException(400, "Pesan tidak boleh kosong.")
    if inp.internal and not can_manage_support:
        raise HTTPException(403, "Catatan internal hanya untuk staff support.")
    db.add(SupportMessage(
        ticket_id=ticket.id,
        sender_id=user.id,
        message=message,
        is_internal=bool(inp.internal and can_manage_support),
    ))
    ticket.updated_at = utcnow()
    if not can_manage_support and ticket.status in ("resolved", "closed"):
        ticket.status = "open"
    _write_audit(
        db, user, "support_ticket_message", "support_ticket", ticket.id,
        {"internal": bool(inp.internal and can_manage_support)}, request,
    )
    db.commit()
    return {"ok": True}


# ─────────────────────────── stats & logs ───────────────────────────
@router.get("/stats")
def get_stats(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_dashboard_access(db, user)
    qs = _visible_queries(db, user)
    ids = [q.id for q in qs]
    total = failed = posts_24h = 0
    # Bug #3 fix: success_rate dihitung dari 7 hari terakhir agar tidak misleading
    # (kalau dulu banyak error tapi sekarang bagus, angkanya tetap jelek kalau all-time)
    rate_window = utcnow() - timedelta(days=7)
    rate_ok = rate_fail = 0
    if ids:
        total = db.query(Log).filter(Log.query_id.in_(ids), Log.level == "SUCCESS").count()
        failed = db.query(Log).filter(Log.query_id.in_(ids), Log.level == "ERROR").count()
        posts_24h = db.query(Log).filter(
            Log.query_id.in_(ids), Log.level == "SUCCESS",
            Log.created_at >= utcnow() - timedelta(hours=24)
        ).count()
        rate_ok = db.query(Log).filter(
            Log.query_id.in_(ids), Log.level == "SUCCESS",
            Log.created_at >= rate_window
        ).count()
        rate_fail = db.query(Log).filter(
            Log.query_id.in_(ids), Log.level == "ERROR",
            Log.created_at >= rate_window
        ).count()
    rate = round(rate_ok * 100 / (rate_ok + rate_fail)) if (rate_ok + rate_fail) else None
    return {
        "total_posts": total, "failed": failed, "posts_24h": posts_24h,
        "success_rate": rate,
        "log_retention_days": 30,
        "active": sum(1 for q in qs if q.status == "active"),
        "scheduled": len(qs),
    }


@router.get("/stats/activity")
def get_activity(days: int = 7, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_dashboard_access(db, user)
    days = max(1, min(days, 30))
    ids = [q.id for q in _visible_queries(db, user)]
    today = utcnow().date()
    buckets = {(today - timedelta(days=i)).isoformat(): {"success": 0, "error": 0} for i in range(days - 1, -1, -1)}
    if ids:
        since = utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
        rows = db.query(Log.level, Log.created_at).filter(Log.query_id.in_(ids), Log.created_at >= since).all()
        for level, ts in rows:
            # ts adalah naive UTC — gunakan date() langsung (UTC)
            ts_date = ts.date() if hasattr(ts, 'date') else ts
            b = buckets.get(ts_date.isoformat())
            if b is None:
                continue
            if level == "SUCCESS":
                b["success"] += 1
            elif level == "ERROR":
                b["error"] += 1
    return [{"date": d, **v} for d, v in buckets.items()]


@router.get("/logs")
def get_logs(limit: int = 50, user: User = Depends(current_user), db: Session = Depends(get_db)):
    limit = max(1, min(limit, 500))
    ids = [q.id for q in _visible_queries(db, user)]
    if not ids:
        return []
    rows = (db.query(Log)
              .filter(Log.query_id.in_(ids), Log.query_id.isnot(None))
              .order_by(Log.id.desc()).limit(limit).all())
    return [{"level": r.level, "message": r.message, "ts": _iso(r.created_at)} for r in rows]


# ─────────────────────────── accounts ───────────────────────────
class TokenCheckIn(BaseModel):
    token: str
    proxy: str = ""


_account_identity_tasks = {}


async def _account_identity(user_id, token, proxy, origin, *, trace_id=None, account_id=None):
    """Share only an unfinished identity check for the same user and transport."""
    loop = asyncio.get_running_loop()
    key = (loop, user_id, hashlib.sha256(token.encode()).digest(),
           hashlib.sha256(proxy.encode()).digest())
    task = _account_identity_tasks.get(key)
    if task is None or task.done():
        async def validate():
            async with Discord(token, proxy) as dc:
                dc.trace_origin = origin
                dc.trace_account_id = account_id
                if trace_id is not None:
                    dc.trace_id = trace_id
                return await dc.me()

        task = loop.create_task(validate())
        _account_identity_tasks[key] = task

        def forget(done):
            if _account_identity_tasks.get(key) is done:
                _account_identity_tasks.pop(key, None)
            # A disconnected caller may leave no waiter for this task.
            if not done.cancelled():
                done.exception()

        task.add_done_callback(forget)
    else:
        log.info("LEPOST_DIAG identity_validation_shared origin=%s account_id=%s transport=%s",
                 origin, account_id, "proxy" if proxy else "direct")
    # One cancelled HTTP handler must not close another handler's validation session.
    return dict(await asyncio.shield(task))


@router.post("/accounts/check-token")
async def check_token(data: TokenCheckIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    token, proxy = data.token.strip(), data.proxy.strip()
    if proxy:
        _require_feature(db, user, "allow_proxy")
    if not token:
        raise HTTPException(400, "Token kosong")
    result = await _account_identity(user.id, token, proxy, 'account_precheck')
    if "error" in result:
        if is_credential_rejection(result):
            return {"valid": False, "message": "Token tidak valid / sudah mati"}
        return {"valid": None, "message": "Validitas tidak dapat dikonfirmasi; pemeriksaan ditolak atau gagal."}
    return {"valid": True, "username": result.get("username", ""), "id": result.get("id", "")}

@router.post("/accounts")
async def add_account(data: AccountIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from time import perf_counter
    import secrets
    diagnostic_id = secrets.token_hex(8)
    diagnostic_started = perf_counter()
    diagnostic_stage = "precheck"
    log.info("LEPOST_DIAG add_account_start trace_id=%s", diagnostic_id)
    try:
        token, proxy = data.token.strip(), data.proxy.strip()
        if proxy:
            _require_feature(db, user, "allow_proxy")
        if proxy and not PROXY_RE.match(proxy):
            raise HTTPException(400, "Format proxy salah (contoh: socks5://user:pass@host:1080)")
        # cek lisensi & limit akun (admin bebas)
        _require_active_license(db, user)
        if not user.is_admin:
            ul = _get_ul(db, user.id)
            if ul and ul.max_accounts > 0:
                cur = _user_account_count(db, user.id)
                if cur >= ul.max_accounts:
                    raise HTTPException(403, f"Sudah mencapai limit {ul.max_accounts} akun")
        diagnostic_stage = "identity_validation"
        result = await _account_identity(user.id, token, proxy, 'account_add',
                                         trace_id=diagnostic_id)
        if "error" in result:
            if is_credential_rejection(result):
                raise HTTPException(400, "Token ga valid / udah mati (401)")
            _discord_fail(result, "Gagal cek token")
        if not user.is_admin:
            ul = _lock_active_license(db, user)
            if proxy and not ul.allow_proxy:
                raise HTTPException(403, "Fitur proxy belum aktif pada lisensi kamu.")
            if ul.max_accounts > 0 and _user_account_count(db, user.id) >= ul.max_accounts:
                raise HTTPException(403, f"Sudah mencapai limit {ul.max_accounts} akun")
        diagnostic_stage = "database_save"
        a = Account(
            owner_id=user.id, label=data.label.strip(),
            token_enc=_enc_token(token), proxy=proxy, token_valid=True, token_checked_at=utcnow(),
            discord_username=result.get("username", ""),
            dc_id=str(result.get("id", "")),
            dc_avatar=result.get("avatar", "") or "",
        )
        db.add(a)
        db.commit()
        _trace_saved_token(a, token, 'account_add')
        log.info("LEPOST_DIAG add_account_complete trace_id=%s elapsed_ms=%d", diagnostic_id, int((perf_counter() - diagnostic_started) * 1000))
        return {"id": a.id, "label": a.label, "dc_user": a.discord_username, "proxy": bool(a.proxy)}
    except Exception as exc:
        log.warning("LEPOST_DIAG add_account_failed trace_id=%s stage=%s exception_type=%s elapsed_ms=%d",
                    diagnostic_id, diagnostic_stage, type(exc).__name__,
                    int((perf_counter() - diagnostic_started) * 1000))
        raise


@router.delete("/accounts/{aid}")
async def del_account(aid: int, request: Request = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        _lock_license(db, user)
    acc = _get_account(db, aid, user)
    owned = _owned_ids(db, user)
    affected = []
    for query in db.query(Query).all():
        if aid in _q_acc_ids(query):
            if not _owns_query(query, owned):
                raise HTTPException(409, "Referensi akun tidak konsisten. Akun belum dihapus; hubungi owner.")
            affected.append(query)
    # Keep the row as a credential-free ownership/history anchor. Never delete
    # Query or Log rows, or alter stored targets/messages during account removal.
    for query in affected:
        query.status = 'stopped'
    acc.deleted_at = utcnow()
    acc.token_enc = ''
    acc.token_valid = False
    acc.proxy = ''
    acc.keep_online = 0
    acc.rpc_json = '{}'
    from app.auto_reply import AutoReplySetting
    setting = db.get(AutoReplySetting, aid)
    if setting:
        setting.enabled = False
    db.commit()
    # Cancel in-flight workers before replying; fresh workers cannot use this account.
    if request is not None:
        import asyncio
        tasks = getattr(request.app.state, 'tasks', {})
        stopped = [tasks.pop(query.id) for query in affected if query.id in tasks]
        for task in stopped:
            task.cancel()
        if stopped:
            await asyncio.gather(*stopped, return_exceptions=True)
    from app.worker import stop_gateway
    await stop_gateway(aid)
    return {"ok": True, "preserved_queries": len(affected)}


class AccountPatch(BaseModel):
    token: Optional[str] = Field(default=None, min_length=10)
    proxy: Optional[str] = None
    label: Optional[str] = Field(default=None, min_length=1, max_length=64)


@router.patch("/accounts/{aid}")
async def patch_account(aid: int, data: AccountPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = _get_account(db, aid, user)
    if data.proxy and data.proxy.strip():
        _require_feature(db, user, "allow_proxy")
    if data.token is not None:
        token = data.token.strip()
        proxy = data.proxy.strip() if data.proxy is not None else effective_account_proxy(db, acc)
        if proxy and not PROXY_RE.match(proxy):
            raise HTTPException(400, "Format proxy salah (contoh: socks5://user:pass@host:1080)")
        result = await _account_identity(user.id, token, proxy, 'account_replace',
                                         account_id=aid)
        if "error" in result:
            if is_credential_rejection(result):
                raise HTTPException(400, "Token baru ga valid / udah mati (401)")
            _discord_fail(result, "Gagal cek token baru")
        acc.token_valid = True
        acc.token_checked_at = utcnow()
        acc.token_enc = _enc_token(token)
        acc.discord_username = result.get("username", acc.discord_username)
        acc.dc_id = str(result.get("id", getattr(acc, "dc_id", "") or ""))
        acc.dc_avatar = result.get("avatar", "") or getattr(acc, "dc_avatar", "") or ""
        if data.proxy is not None:
            acc.proxy = proxy
        # Reset last_run semua query yang pakai akun ini supaya worker tidak
        # ikut-ikutan cooldown akun lama dan langsung bisa posting dengan token baru
        for q in db.query(Query).all():
            try:
                acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]")}
            except Exception:
                acc_ids = set()
            if aid in acc_ids:
                q.last_run = None
    if data.label is not None:
        acc.label = data.label.strip() or acc.label
    db.commit()
    if data.token is not None:
        _trace_saved_token(acc, token, 'account_replace')
    return {"id": acc.id, "label": acc.label, "dc_user": acc.discord_username, "proxy": bool(acc.proxy)}


@router.post("/accounts/{aid}/sync-profile")
async def sync_account_profile(aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Refresh dc_id, dc_avatar, discord_username dari Discord API untuk akun lama yang belum punya data ini."""
    acc = _get_account(db, aid, user)
    async with Discord(_dec_token(acc.token_enc), effective_account_proxy(db, acc)) as dc:
        dc.trace_origin = 'account_profile'
        dc.trace_account_id = aid
        result = await dc.me()
    if "error" in result:
        raise HTTPException(400, "Sinkronisasi profil gagal atau akses ditolak.")
    acc.discord_username = result.get("username", acc.discord_username)
    acc.dc_id = str(result.get("id", "") or "")
    acc.dc_avatar = result.get("avatar", "") or ""
    db.commit()
    return {"dc_id": acc.dc_id, "dc_avatar": acc.dc_avatar, "discord_username": acc.discord_username}

@router.get("/fetch/guilds/{account_id}")
async def fetch_guilds(account_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = _get_account(db, account_id, user)
    async with Discord(_dec_token(acc.token_enc), effective_account_proxy(db, acc)) as dc:
        res = await dc.get_guilds()
    if not isinstance(res, list):
        _discord_fail(res, "Gagal ambil server")
    return sorted(
        ({"id": g["id"], "name": g["name"]} for g in res),
        key=lambda g: g["name"].lower(),
    )


@router.get("/fetch/channels/{account_id}/{guild_id}")
async def fetch_channels(
    account_id: int, guild_id: str,
    user: User = Depends(current_user), db: Session = Depends(get_db),
):
    if not guild_id.isdigit():
        raise HTTPException(400, "Guild ID ga valid")
    acc = _get_account(db, account_id, user)
    async with Discord(_dec_token(acc.token_enc), effective_account_proxy(db, acc)) as dc:
        res = await dc.get_channels(guild_id)
    if not isinstance(res, list):
        _discord_fail(res, "Gagal ambil channel")
    text_ch = sorted(
        (c for c in res if c.get("type") == 0),
        key=lambda c: (c.get("position", 0), c.get("name", "")),
    )
    return [{"id": c["id"], "name": c["name"], "slowmode": c.get("rate_limit_per_user", 0) or 0} for c in text_ch]


# ─────────────────────────── queries ───────────────────────────
@router.get("/queries")
def list_queries(user: User = Depends(current_user), db: Session = Depends(get_db)):
    accounts = {a.id:a for a in db.query(Account).filter_by(owner_id=user.id).all()}
    return [_q_out(q, accounts) for q in _visible_queries(db, user)]


@router.get("/queries/{query_type}/start-all")
def bulk_start_status(query_type: Literal["auto", "bypass"], user: User = Depends(current_user)):
    from app.bulk_start import status
    return status(user.id, query_type)


@router.post("/queries/{query_type}/start-all")
async def start_queries_sequentially(query_type: Literal["auto", "bypass"], user: User = Depends(current_user), db: Session = Depends(get_db)):
    from app.bulk_start import start
    if query_type == "bypass":
        _require_feature(db, user, "allow_bypass")
    else:
        _require_active_license(db, user)
    active_ids = {aid for aid, in db.query(Account.id).filter(Account.owner_id == user.id, Account.deleted_at.is_(None)).all()}
    ids = [q.id for q in _visible_queries(db, user)
           if q.query_type == query_type and q.status != "active"
           and len(_q_acc_ids(q) & active_ids) >= (2 if query_type == 'bypass' else 1)]
    return start(user.id, query_type, ids)


@router.delete("/queries/{query_type}/start-all")
async def cancel_bulk_start(query_type: Literal["auto", "bypass"], user: User = Depends(current_user)):
    from app.bulk_start import cancel
    await cancel(user.id, query_type)
    return {"ok": True}


@router.post("/queries")
def add_query(data: QueryIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if data.query_type == "bypass":
        target_ids = [target.account_id for target in data.bypass_data]
        if len(set(target_ids)) < 2:
            raise HTTPException(400, "Bypass membutuhkan minimal 2 akun yang berbeda.")
    _check_targets(db, user, data.bypass_data)
    _check_channel(data.channel_id)
    _check_webhook(data.webhook_url)
    if data.query_type == "auto":
        if len(data.bypass_data) != 1:
            raise HTTPException(400, "Auto post harus tepat 1 akun")
        if not data.content.strip():
            raise HTTPException(400, "Pesan teks wajib diisi")
    # cek lisensi aktif & hak fitur di sisi server (admin bebas)
    _require_active_license(db, user)
    if not user.is_admin:
        ul = _lock_active_license(db, user)
        # An account can be removed while this request is validating its input.
        _check_targets(db, user, data.bypass_data)
        if data.query_type == "bypass" and (ul is None or not ul.allow_bypass):
            raise HTTPException(403, "Fitur Bypass belum aktif pada lisensi kamu.")
        if ul and ul.max_queries > 0:
            # Hitung total query milik user (lewat akun yang dimiliki)
            acc_ids = _owned_ids(db, user)
            total_queries = 0
            for q in db.query(Query.bypass_data).all():
                try:
                    q_acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]") if "account_id" in t}
                except (ValueError, KeyError, TypeError):
                    q_acc_ids = set()
                if q_acc_ids & acc_ids:
                    total_queries += 1
            if total_queries >= ul.max_queries:
                raise HTTPException(403, f"Sudah mencapai limit {ul.max_queries} query. Hapus query lain dulu.")
    q = Query(
        query_type=data.query_type,
        bypass_data=json.dumps([_dump(t) for t in data.bypass_data]),
        guild_id=data.guild_id, channel_id=data.channel_id, channel_name=data.channel_name,
        content=data.content, embed_json=json.dumps(data.embed),
        webhook_url=data.webhook_url, delay_min=data.delay_min, delay_random_min=data.delay_random_min,
        typing_sim=data.typing_sim, status="stopped",
    )
    db.add(q)
    db.commit()
    return {"id": q.id}


@router.patch("/queries/{qid}")
def update_query(qid: int, data: QueryPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = _get_query(db, qid, user)
    d = _dump(data, exclude_unset=True)
    
    # Tracking perubahan signifikan yang butuh reset last_run
    need_reset_lastrun = False
    
    # cek lisensi aktif kalau mau set status=active (admin bebas)
    if d.get("status") == "active" and not user.is_admin:
        license_row = _lock_active_license(db, user)
        if q.query_type == "bypass" and not license_row.allow_bypass:
            raise HTTPException(403, "Fitur Bypass belum aktif pada paket kamu.")
    
    if d.get("channel_id") is not None:
        _check_channel(d["channel_id"])
        # Channel berubah → reset last_run (channel baru, cooldown baru)
        if d["channel_id"] != q.channel_id:
            need_reset_lastrun = True
    
    if "bypass_data" in d:
        _check_targets(db, user, data.bypass_data or [])
        # Cek apakah ada perubahan akun
        try:
            old_acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]")}
            new_acc_ids = {t.account_id for t in (data.bypass_data or [])}
            # Kalau akun berubah (add/remove/replace) → reset last_run
            if old_acc_ids != new_acc_ids:
                need_reset_lastrun = True
        except (ValueError, KeyError, TypeError):
            need_reset_lastrun = True  # Error parsing, reset aja buat safety
        
        old = json.loads(q.bypass_data or '[]')
        archived_ids = {aid for aid, in db.query(Account.id).filter(Account.owner_id == user.id, Account.deleted_at.isnot(None)).all()}
        retained = [target for target in old if target.get('account_id') in archived_ids]
        q.bypass_data = json.dumps([_dump(t) for t in (data.bypass_data or [])] + retained)
    
    if "webhook_url" in d:
        _check_webhook(d["webhook_url"] or "")
        q.webhook_url = d["webhook_url"] or ""
    
    if "embed" in d:
        q.embed_json = json.dumps(d["embed"] or {})
    
    for f in ("status", "content", "guild_id", "channel_id", "channel_name", "delay_min", "delay_random_min", "typing_sim"):
        if f in d and d[f] is not None:
            setattr(q, f, d[f])
    
    if q.status == 'active':
        targets = json.loads(q.bypass_data or '[]')
        active_ids = {aid for aid, in db.query(Account.id).filter(Account.owner_id == user.id, Account.deleted_at.is_(None)).all()}
        usable = {int(target['account_id']) for target in targets if target.get('account_id') in active_ids}
        if len(usable) < (2 if q.query_type == 'bypass' else 1):
            raise HTTPException(400, "Akun query belum cukup. Edit query dan pilih akun pengganti; pesan tetap tersimpan.")

    # Reset last_run kalau ada perubahan signifikan
    # Supaya query bisa langsung posting, tidak nunggu cooldown lama
    if need_reset_lastrun:
        q.last_run = None
    
    db.commit()
    return {"ok": True}


@router.post("/queries/{qid}/reset-cooldown")
def reset_query_cooldown(qid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Reset cooldown semua akun di query ini supaya bisa langsung kirim."""
    from app.models import ChannelState
    q = _get_query(db, qid, user)
    ch_id = q.channel_id
    # Reset cooldown semua akun yang ada di query ini
    try:
        acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]")}
    except (ValueError, KeyError, TypeError):
        acc_ids = set()
    
    reset_count = 0
    for acc_id in acc_ids:
        row = db.query(ChannelState).filter_by(
            account_id=acc_id,
            channel_id=ch_id
        ).first()
        if row:
            row.next_allowed_at = None
            reset_count += 1
        else:
            reset_count += 1
    # Bangunkan worker yang sedang tidur: perubahan last_run memotong sleep
    q.last_run = None

    db.commit()
    return {"ok": True, "channel_id": ch_id, "accounts_reset": reset_count}


@router.delete("/queries/{qid}")
def del_query(qid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = _get_query(db, qid, user)
    if q.status == "active":
        raise HTTPException(400, "Stop query dulu sebelum menghapus.")
    db.query(Log).filter(Log.query_id == qid).delete()
    db.delete(q)
    db.commit()
    return {"ok": True}


# ─────────────────────────── admin: keys ───────────────────────────
STAFF_ROLE_PERMISSIONS = {
    "owner": {"admin.full", "analytics.view", "monitoring.view", "support.manage", "security.view"},
    "admin": {"admin.full", "analytics.view", "monitoring.view", "support.manage", "security.view"},
    "support": {"support.manage"},
    "analyst": {"analytics.view", "monitoring.view", "security.view"},
}


def _staff_role(db: Session, user: User) -> Optional[str]:
    if user.is_admin:
        return "owner"
    assignment = db.query(AdminStaff).filter_by(user_id=user.id).first()
    return assignment.role if assignment else None


def _staff_has_permission(db: Session, user: User, permission: str) -> bool:
    if user.is_admin:
        return True
    role = _staff_role(db, user)
    return permission in STAFF_ROLE_PERMISSIONS.get(role or "", set())


def _require_admin(user: User, db: Session, permission: Optional[str] = None):
    if user.is_admin:
        return
    role = _staff_role(db, user)
    if role == "admin":
        return
    if permission and permission in STAFF_ROLE_PERMISSIONS.get(role or "", set()):
        return
    raise HTTPException(403, "Akses admin tidak diizinkan untuk role ini.")


def _require_owner(user: User):
    if not user.is_admin:
        raise HTTPException(403, "Hanya Super Admin yang dapat mengelola staff.")

def _protect_super_admin_target(actor: User, target: User):
    if target.is_admin and not actor.is_admin:
        raise HTTPException(403, "Staff tidak dapat mengubah akun Super Admin.")



@router.get("/admin/staff")
def admin_list_staff(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_owner(user)
    rows = db.query(AdminStaff).order_by(AdminStaff.created_at.desc()).all()
    items = []
    for row in rows:
        target = db.get(User, row.user_id)
        if target:
            items.append({
                "user_id": target.id,
                "username": target.username,
                "role": row.role,
                "created_at": _iso(row.created_at),
            })
    return {"items": items}


@router.post("/admin/staff")
def admin_assign_staff(inp: StaffCreateIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_owner(user)
    target = db.get(User, inp.user_id)
    if not target or target.is_admin:
        raise HTTPException(404, "User staff tidak ditemukan.")
    if target.is_suspended:
        raise HTTPException(400, "Aktifkan user terlebih dahulu sebelum menjadikannya staff.")
    assignment = db.query(AdminStaff).filter_by(user_id=target.id).first()
    if assignment is None:
        assignment = AdminStaff(user_id=target.id, role=inp.role, created_by=user.id)
        db.add(assignment)
    else:
        assignment.role = inp.role
    _write_audit(db, user, "staff_role_assigned", "user", target.id, {"role": inp.role})
    db.commit()
    return {"ok": True, "user_id": target.id, "role": inp.role}


@router.delete("/admin/staff/{uid}")
def admin_remove_staff(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_owner(user)
    assignment = db.query(AdminStaff).filter_by(user_id=uid).first()
    if not assignment:
        raise HTTPException(404, "Staff tidak ditemukan.")
    _write_audit(db, user, "staff_role_removed", "user", uid, {"role": assignment.role})
    db.delete(assignment)
    db.commit()
    return {"ok": True}


@router.get("/admin/support/tickets")
def admin_list_support_tickets(
    status_filter: Optional[Literal["open", "in_progress", "resolved", "closed"]] = None,
    search: str = "",
    page: int = 1,
    per_page: int = 20,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db, 'support.manage')
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    query = db.query(SupportTicket).outerjoin(User, SupportTicket.user_id == User.id)
    if status_filter:
        query = query.filter(SupportTicket.status == status_filter)
    term = search.strip()[:100]
    if term:
        like = f"%{term}%"
        query = query.filter(or_(SupportTicket.subject.ilike(like), User.username.ilike(like)))
    total = query.count()
    tickets = query.order_by(SupportTicket.updated_at.desc(), SupportTicket.id.desc()).offset((page - 1) * per_page).limit(per_page).all()
    return {
        "items": [_ticket_summary(db, ticket, include_internal=True) for ticket in tickets],
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": (total + per_page - 1) // per_page,
    }


@router.patch("/admin/support/tickets/{ticket_id}")
def admin_update_support_ticket(
    ticket_id: int,
    inp: SupportTicketPatch,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db, 'support.manage')
    ticket = db.get(SupportTicket, ticket_id)
    if not ticket:
        raise HTTPException(404, "Tiket tidak ditemukan.")
    changed = {}
    if inp.status is not None:
        ticket.status = inp.status
        changed["status"] = inp.status
    if inp.priority is not None:
        ticket.priority = inp.priority
        changed["priority"] = inp.priority
    ticket.updated_at = utcnow()
    _write_audit(db, user, "support_ticket_updated", "support_ticket", ticket.id, changed)
    db.commit()
    return {"ok": True}


@router.get("/admin/audit-logs")
def admin_list_audit_logs(
    page: int = 1,
    per_page: int = 50,
    action: str = "",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db, 'security.view')
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    query = db.query(AuditLog)
    if action.strip():
        query = query.filter(AuditLog.action == action.strip()[:64])
    total = query.count()
    rows = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).offset((page - 1) * per_page).limit(per_page).all()
    items = []
    for row in rows:
        actor = db.get(User, row.actor_id) if row.actor_id else None
        try:
            details = json.loads(row.details_json or "{}")
        except (ValueError, TypeError):
            details = {}
        items.append({
            "id": row.id,
            "actor_id": row.actor_id,
            "actor": actor.username if actor else "User dihapus",
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "ip_address": row.ip_address,
            "details": details,
            "created_at": _iso(row.created_at),
        })
    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": (total + per_page - 1) // per_page,
    }


@router.get("/admin/analytics/overview")
def admin_analytics_overview(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Business analytics from recorded customer, license, and log rows only."""
    _require_admin(user, db, 'analytics.view')
    now = utcnow()
    since_7d = now - timedelta(days=7)
    since_30d = now - timedelta(days=30)
    expiring_cutoff = now + timedelta(days=7)

    staff_ids = {row[0] for row in db.query(AdminStaff.user_id).all()}
    customers = [
        customer for customer in db.query(User).filter(User.is_admin == False).all()
        if customer.id not in staff_ids
    ]
    licenses_by_user = {row.user_id: row for row in db.query(UserLicense).all()}
    customer_counts = {
        "total": len(customers),
        "active": 0,
        "expired": 0,
        "suspended": 0,
        "without_license": 0,
        "expiring_7d": 0,
    }
    for customer in customers:
        license_row = licenses_by_user.get(customer.id)
        if customer.is_suspended:
            customer_counts["suspended"] += 1
            continue
        if license_row is None:
            customer_counts["without_license"] += 1
            continue
        if license_row.expires_at is not None and license_row.expires_at <= now:
            customer_counts["expired"] += 1
            continue
        customer_counts["active"] += 1
        if license_row.expires_at is not None and now < license_row.expires_at <= expiring_cutoff:
            customer_counts["expiring_7d"] += 1

    keys_total = db.query(License).count()
    keys_used = db.query(License).filter(License.used_by.isnot(None)).count()
    keys_redeemed_30d = db.query(License).filter(
        License.used_at.isnot(None), License.used_at >= since_30d
    ).count()

    success_7d = db.query(Log).filter(
        Log.query_id.isnot(None), Log.level == "SUCCESS", Log.created_at >= since_7d
    ).count()
    error_7d = db.query(Log).filter(
        Log.query_id.isnot(None), Log.level == "ERROR", Log.created_at >= since_7d
    ).count()
    activity_rows = db.query(Log).filter(
        Log.query_id.isnot(None), Log.created_at >= since_30d
    ).all()
    buckets = {}
    for row in activity_rows:
        day = row.created_at.date().isoformat()
        bucket = buckets.setdefault(day, {"date": day, "success": 0, "error": 0})
        if row.level == "SUCCESS":
            bucket["success"] += 1
        elif row.level == "ERROR":
            bucket["error"] += 1
    daily_activity = []
    for offset in range(29, -1, -1):
        day = (now.date() - timedelta(days=offset)).isoformat()
        daily_activity.append(buckets.get(day, {"date": day, "success": 0, "error": 0}))

    total_7d = success_7d + error_7d
    return {
        "generated_at": _iso(now),
        "customers": customer_counts,
        "licenses": {
            "keys_total": keys_total,
            "keys_used": keys_used,
            "keys_available": max(0, keys_total - keys_used),
            "keys_redeemed_30d": keys_redeemed_30d,
        },
        "operations": {
            "accounts_total": db.query(Account).filter(Account.deleted_at.is_(None)).count(),
            "queries_total": db.query(Query).count(),
            "queries_active": db.query(Query).filter_by(status="active").count(),
            "posts_success_7d": success_7d,
            "posts_error_7d": error_7d,
            "success_rate_7d": round(success_7d / total_7d * 100, 1) if total_7d else None,
            "daily_activity_30d": daily_activity,
            "analysis_window_days": 30,
            "log_retention_days": 30,
        },
        "revenue": {
            "amount": None,
            "currency": None,
            "status": "unavailable",
            "reason": "Belum ada catatan transaksi pembayaran yang terverifikasi.",
        },
        "retention": {
            "rate": None,
            "status": "unavailable",
            "reason": "Belum ada histori siklus pelanggan yang cukup untuk menghitung retensi secara valid.",
        },
    }


@router.get("/admin/monitoring/overview")
def admin_monitoring_overview(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Operational snapshot from live DB rows and this process's runtime heartbeats."""
    _require_admin(user, db, 'monitoring.view')
    now = utcnow()
    since = now - timedelta(hours=24)

    total_users = db.query(User).filter(User.is_admin == False).count()
    suspended_users = db.query(User).filter(User.is_admin == False, User.is_suspended == True).count()
    total_accounts = db.query(Account).filter(Account.deleted_at.is_(None)).count()
    active_queries = db.query(Query).filter(Query.status == "active").all()
    stopped_queries = db.query(Query).filter(Query.status != "active").count()
    total_queries = db.query(Query).count()
    success_24h = db.query(Log).filter(Log.level == "SUCCESS", Log.created_at >= since).count()
    error_24h = db.query(Log).filter(Log.level == "ERROR", Log.created_at >= since).count()

    from app.worker import _worker_runtime, _worker_runtime_lock, _scheduler_runtime
    with _worker_runtime_lock:
        runtime_snapshot = {qid: dict(state) for qid, state in _worker_runtime.items()}
        scheduler_state = dict(_scheduler_runtime)

    def heartbeat_age(state):
        heartbeat = state.get("heartbeat_at")
        if not heartbeat:
            return None
        try:
            stamp = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
            return max(0, int((now - stamp).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return None

    workers = []
    running_workers = 0
    not_confirmed_workers = 0
    worker_errors = 0
    for q in active_queries:
        state = runtime_snapshot.get(q.id) or {}
        age = heartbeat_age(state)
        fresh = age is not None and age <= 180
        if fresh and state.get("last_error"):
            worker_status = "error"
            worker_errors += 1
            not_confirmed_workers += 1
        elif fresh and state.get("status") == "running":
            worker_status = "running"
            running_workers += 1
        else:
            worker_status = "waiting" if not state else "stale"
            not_confirmed_workers += 1
        workers.append({
            "query_id": q.id,
            "query_type": q.query_type,
            "channel_name": q.channel_name or q.channel_id,
            "status": worker_status,
            "heartbeat_age_seconds": age,
            "last_error": state.get("last_error"),
        })

    scheduler_age = heartbeat_age(scheduler_state)
    scheduler_fresh = scheduler_age is not None and scheduler_age <= 30
    if scheduler_fresh and scheduler_state.get("last_error"):
        scheduler_status = "error"
    elif scheduler_fresh and scheduler_state.get("status") == "running":
        scheduler_status = "running"
    else:
        scheduler_status = "stale" if scheduler_state else "waiting"

    host = {
        "load_average": None,
        "memory_total_mb": None,
        "memory_available_mb": None,
        "memory_used_percent": None,
        "memory_scope": None,
        "memory_source": None,
    }
    try:
        host["load_average"] = [round(float(v), 2) for v in os.getloadavg()]
    except (AttributeError, OSError, TypeError, ValueError, NotImplementedError):
        pass

    # Prefer cgroup memory limits so Railway/container metrics do not accidentally
    # display the physical host's RAM as if it belonged to this application.
    cgroup_paths = (
        ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max", "cgroup-v2"),
        ("/sys/fs/cgroup/memory/memory.usage_in_bytes",
         "/sys/fs/cgroup/memory/memory.limit_in_bytes", "cgroup-v1"),
    )
    for usage_path, limit_path, source in cgroup_paths:
        try:
            with open(usage_path, "r", encoding="ascii") as usage_file:
                used_bytes = int(usage_file.read().strip())
            with open(limit_path, "r", encoding="ascii") as limit_file:
                limit_raw = limit_file.read().strip()
            if limit_raw == "max":
                continue
            limit_bytes = int(limit_raw)
            if limit_bytes <= 0 or limit_bytes >= (1 << 60) or used_bytes < 0 or used_bytes > limit_bytes:
                continue
            host["memory_total_mb"] = round(limit_bytes / (1024 * 1024), 1)
            host["memory_available_mb"] = round((limit_bytes - used_bytes) / (1024 * 1024), 1)
            host["memory_used_percent"] = round(used_bytes / limit_bytes * 100, 1)
            host["memory_scope"] = "container"
            host["memory_source"] = source
            break
        except (OSError, ValueError, UnicodeError):
            continue

    # Fall back to actual host memory only when cgroup limits are unavailable.
    if host["memory_total_mb"] is None:
        try:
            meminfo = {}
            with open("/proc/meminfo", "r", encoding="ascii") as mem_file:
                for line in mem_file:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                        meminfo[parts[0]] = int(parts[1])
            total_kb = meminfo.get("MemTotal:")
            available_kb = meminfo.get("MemAvailable:")
            if total_kb and available_kb is not None and 0 <= available_kb <= total_kb:
                host["memory_total_mb"] = round(total_kb / 1024, 1)
                host["memory_available_mb"] = round(available_kb / 1024, 1)
                host["memory_used_percent"] = round((total_kb - available_kb) / total_kb * 100, 1)
                host["memory_scope"] = "host"
                host["memory_source"] = "procfs"
        except (OSError, ValueError, UnicodeError):
            pass

    return {
        "generated_at": _iso(now),
        "database": {
            "customers": total_users,
            "suspended_customers": suspended_users,
            "accounts": total_accounts,
            "queries_total": total_queries,
            "queries_active": len(active_queries),
            "queries_stopped": stopped_queries,
            "posts_success_24h": success_24h,
            "posts_error_24h": error_24h,
        },
        "workers": {
            "active_queries": len(active_queries),
            "running": running_workers,
            "not_confirmed": not_confirmed_workers,
            "errors": worker_errors,
            "items": workers,
        },
        "scheduler": {
            "status": scheduler_status,
            "heartbeat_age_seconds": scheduler_age,
            "last_error": scheduler_state.get("last_error"),
        },
        "host": host,
        "data_sources": {
            "database": "live",
            "worker_heartbeat": "process-local",
            "scheduler_heartbeat": "process-local",
            "memory": host["memory_source"] or "unavailable",
            "cpu_load": "os.getloadavg" if host["load_average"] is not None else "unavailable",
        },
    }


@router.get("/admin/keys/paginated")
def admin_list_keys_paginated(
    page: int = 1,
    per_page: int = 20,
    search: str = "",
    status_filter: Optional[Literal["available", "used"]] = None,
    sort: Literal["newest", "oldest"] = "newest",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db)
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    query = db.query(License).outerjoin(User, License.used_by == User.id)
    term = search.strip()[:100]
    if term:
        like = f"%{term}%"
        conditions = [License.key.ilike(like), License.note.ilike(like), User.username.ilike(like)]
        if term.isdigit():
            conditions.append(License.used_by == int(term))
        query = query.filter(or_(*conditions))
    if status_filter == "available":
        query = query.filter(License.used_by.is_(None))
    elif status_filter == "used":
        query = query.filter(License.used_by.isnot(None))
    total = query.count()
    order = License.id.asc() if sort == "oldest" else License.id.desc()
    rows = query.order_by(order).offset((page - 1) * per_page).limit(per_page).all()
    items = []
    for key in rows:
        used_name = None
        if key.used_by:
            owner = db.get(User, key.used_by)
            used_name = owner.username if owner else f"uid:{key.used_by}"
        items.append({
            "id": key.id,
            "key": key.key,
            "days": key.days,
            "max_accounts": key.max_accounts,
            "max_queries": key.max_queries,
            "allow_bypass": bool(key.allow_bypass),
            "allow_dashboard": bool(key.allow_dashboard),
            "allow_proxy": bool(key.allow_proxy),
            "allow_rpc": bool(key.allow_rpc),
            "allow_auto_reply": bool(key.allow_auto_reply),

            "note": key.note,
            "used_by": used_name,
            "used_at": _iso(key.used_at),
        })
    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": (total + per_page - 1) // per_page,
    }


@router.get("/admin/keys")
def admin_list_keys(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    keys = db.query(License).order_by(License.id.desc()).all()
    result = []
    for k in keys:
        used_name = None
        if k.used_by:
            u = db.get(User, k.used_by)
            used_name = u.username if u else f"uid:{k.used_by}"
        result.append({
            "id": k.id,
            "key": k.key,
            "days": k.days,
            "max_accounts": k.max_accounts,
            "max_queries": k.max_queries,
            "allow_bypass": bool(k.allow_bypass),
            "allow_dashboard": bool(k.allow_dashboard),
            "allow_proxy": bool(k.allow_proxy),
            "allow_rpc": bool(k.allow_rpc),
            "allow_auto_reply": bool(k.allow_auto_reply),

            "note": k.note,
            "used_by": used_name,
            "used_at": _iso(k.used_at),
        })
    return result


@router.post("/admin/keys")
def admin_create_keys(inp: KeyIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    raise HTTPException(410, "Aktifkan paket langsung dari menu Pengguna.")


# ─────────────────────────── admin: users ───────────────────────────
@router.post("/admin/users/bulk-action")
def admin_bulk_user_action(
    inp: BulkUserAction,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db)
    ids = list(dict.fromkeys(int(uid) for uid in inp.ids))
    if not ids or len(ids) > 100:
        raise HTTPException(400, "Pilih 1 sampai 100 user.")
    targets = db.query(User).filter(User.id.in_(ids), User.is_admin == False).all()
    changed = len(targets)
    if inp.action == "suspend":
        for target in targets:
            target.is_suspended = True
    elif inp.action == "activate":
        for target in targets:
            target.is_suspended = False

    if inp.action in ("suspend", "stop_queries"):
        owned_ids = set()
        for target in targets:
            owned_ids.update(_owned_ids(db, target))
        if owned_ids:
            for query in db.query(Query).filter_by(status="active").all():
                if _q_acc_ids(query) & owned_ids:
                    query.status = "stopped"
    _write_audit(db, user, "users_bulk_action", "user", None, {
        "action": inp.action, "requested": len(ids), "changed": changed,
    })
    db.commit()
    return {"ok": True, "changed": changed, "requested": len(ids)}


@router.get("/admin/users/{uid}/notes")
def admin_list_user_notes(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan.")
    rows = db.query(AdminNote).filter_by(user_id=uid).order_by(AdminNote.created_at.desc(), AdminNote.id.desc()).limit(100).all()
    items = []
    for row in rows:
        author = db.get(User, row.author_id) if row.author_id else None
        items.append({
            "id": row.id,
            "note": row.note,
            "author": author.username if author else "Admin dihapus",
            "created_at": _iso(row.created_at),
        })
    return {"items": items}


@router.post("/admin/users/{uid}/notes")
def admin_create_user_note(uid: int, inp: AdminNoteIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan.")
    note = inp.note.strip()
    if not note:
        raise HTTPException(400, "Catatan tidak boleh kosong.")
    row = AdminNote(user_id=uid, author_id=user.id, note=note)
    db.add(row)
    db.flush()
    _write_audit(db, user, "customer_note_created", "admin_note", row.id, {"user_id": uid})
    db.commit()
    return {"ok": True, "id": row.id}


@router.get("/admin/users/paginated")
def admin_list_users_paginated(
    page: int = 1,
    per_page: int = 20,
    search: str = "",
    status_filter: Optional[Literal["active", "expired", "suspended", "no_license"]] = None,
    sort: Literal["id_desc", "id_asc", "username_asc", "username_desc", "expires_soon"] = "id_desc",
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    _require_admin(user, db)
    page = max(1, page)
    per_page = max(1, min(per_page, 100))
    now = utcnow()
    from app.discord_oauth import DiscordIdentity
    query = db.query(User).outerjoin(UserLicense, UserLicense.user_id == User.id).outerjoin(DiscordIdentity, DiscordIdentity.user_id == User.id).filter(
        ~User.id.in_(db.query(AdminStaff.user_id))
    )
    term = search.strip()[:100]
    if term:
        like = f"%{term}%"
        from app.discord_oauth import DiscordIdentity
        conditions = [User.username.ilike(like), User.id.in_(db.query(DiscordIdentity.user_id).filter(or_(DiscordIdentity.display_name.ilike(like), DiscordIdentity.discord_id.ilike(like))))]
        if term.isdigit():
            conditions.append(User.id == int(term))
        key_user_ids = db.query(License.used_by).filter(
            License.used_by.isnot(None), License.key.ilike(like)
        )
        conditions.append(User.id.in_(key_user_ids))
        query = query.filter(or_(*conditions))
    if status_filter == "suspended":
        query = query.filter(User.is_admin == False, User.is_suspended == True)
    elif status_filter == "no_license":
        query = query.filter(User.is_admin == False, User.is_suspended == False, UserLicense.id.is_(None))
    elif status_filter == "expired":
        query = query.filter(
            User.is_admin == False, User.is_suspended == False,
            UserLicense.id.isnot(None), UserLicense.expires_at.isnot(None),
            UserLicense.expires_at <= now,
        )
    elif status_filter == "active":
        query = query.filter(
            User.is_admin == False, User.is_suspended == False,
            UserLicense.id.isnot(None),
            or_(UserLicense.expires_at.is_(None), UserLicense.expires_at > now),
        )
    total = query.count()
    display_name = func.lower(func.coalesce(func.nullif(DiscordIdentity.display_name, ""), User.username))
    if sort == "id_asc":
        query = query.order_by(User.id.asc())
    elif sort == "username_asc":
        query = query.order_by(display_name.asc(), User.id.asc())
    elif sort == "username_desc":
        query = query.order_by(display_name.desc(), User.id.desc())
    elif sort == "expires_soon":
        query = query.order_by(UserLicense.expires_at.asc().nullslast(), User.id.desc())
    else:
        query = query.order_by(User.id.desc())
    rows = query.offset((page - 1) * per_page).limit(per_page).all()
    pages = (total + per_page - 1) // per_page
    return {
        "items": [_user_out(row, db) for row in rows],
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": pages,
    }


@router.get("/admin/users")
def admin_list_users(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    users = db.query(User).filter(
        ~User.id.in_(db.query(AdminStaff.user_id))
    ).order_by(User.id).all()
    return [_user_out(u, db) for u in users]


@router.get("/admin/users/{uid}/licenses")
def admin_user_license_history(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    if not db.get(User, uid):
        raise HTTPException(404, "User tidak ditemukan")
    rows = db.query(License).filter_by(used_by=uid).order_by(License.used_at.desc(), License.id.desc()).all()
    return [{
        "id": row.id,
        "key": row.key,
        "days": row.days,
        "used_at": _iso(row.used_at),
        "note": row.note or "",
    } for row in rows]


@router.patch("/admin/users/{uid}")
def admin_patch_user(uid: int, inp: UserPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    _protect_super_admin_target(user, target)
    if inp.new_password:
        target.password_hash = hash_pw(inp.new_password)
    ul = _get_ul(db, uid)
    now = utcnow()
    if inp.add_days is not None:
        base = max(ul.expires_at, now) if (ul and ul.expires_at and ul.expires_at > now) else now
        new_exp = base + timedelta(days=inp.add_days)
        if ul:
            ul.expires_at = new_exp
        else:
            ul = UserLicense(user_id=uid, expires_at=new_exp)
            db.add(ul)
    # Never create a perpetual license just because an admin edits feature flags or limits.
    # A customer without a license must receive an explicit duration first.
    if ul is None and any(value is not None for value in (
        inp.max_accounts, inp.max_queries, inp.allow_bypass, inp.allow_dashboard,
        inp.allow_proxy, inp.allow_rpc, inp.allow_auto_reply
    )):
        raise HTTPException(400, "Tambahkan masa aktif lisensi terlebih dahulu sebelum mengatur limit atau fitur.")
    if ul:
        if inp.max_accounts is not None:
            ul.max_accounts = inp.max_accounts
        if inp.max_queries is not None:
            ul.max_queries = inp.max_queries
        if inp.allow_bypass is not None:
            ul.allow_bypass = inp.allow_bypass
        if inp.allow_dashboard is not None:
            ul.allow_dashboard = inp.allow_dashboard
        for feature in ("allow_proxy", "allow_rpc", "allow_auto_reply"):
            value = getattr(inp, feature)
            if value is not None:
                setattr(ul, feature, value)
    from app.discord_oauth import set_user_plan, matches_plan
    if inp.plan_name:
        if inp.add_days is None or inp.add_days <= 0 or not ul or not matches_plan(ul, inp.plan_name):
            raise HTTPException(400, "Paket tidak cocok dengan durasi, limit, atau fitur yang dipilih.")
        set_user_plan(db, uid, inp.plan_name)
    elif ul and any(value is not None for value in (inp.max_accounts, inp.max_queries, inp.allow_bypass, inp.allow_proxy, inp.allow_rpc, inp.allow_auto_reply)):
        set_user_plan(db, uid, None)
    # Removing Bypass entitlement must also stop existing Bypass workers.
    if inp.allow_bypass is False:
        owned = _owned_ids(db, target)
        for q in db.query(Query).filter_by(status="active", query_type="bypass").all():
            if _q_acc_ids(q) & owned:
                q.status = "stopped"
    _write_audit(db, user, "user_updated", "user", uid, {
        "fields": [key for key, value in _dump(inp).items() if value is not None]
    })
    db.commit()
    return {"ok": True}


@router.post("/admin/users/{uid}/stop-queries")
def admin_stop_user_queries(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    _protect_super_admin_target(user, target)
    acc_ids = {i for (i,) in db.query(Account.id).filter(Account.owner_id == uid).all()}
    stopped = 0
    for q in db.query(Query).filter(Query.status == "active").all():
        if _q_acc_ids(q) & acc_ids:
            q.status = "stopped"
            stopped += 1
    db.commit()
    return {"ok": True, "stopped": stopped}

@router.delete("/admin/users/{uid}")
def admin_del_user(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    if target.is_admin:
        raise HTTPException(400, "Tidak bisa menghapus admin")
    # hapus semua data milik user
    owned = _owned_ids(db, target)
    # Bug #5 fix: stop dulu semua query aktif sebelum dihapus,
    # supaya manager_loop cancel worker-nya sebelum akun benar-benar hilang dari DB
    for q in db.query(Query).filter_by(status="active").all():
        if _q_acc_ids(q) & owned:
            q.status = "stopped"
    db.flush()  # commit status=stopped dulu biar manager_loop bisa baca
    # hapus query + log yang milik user ini
    for q in db.query(Query).all():
        if _q_acc_ids(q) & owned:
            db.query(Log).filter(Log.query_id == q.id).delete()
            db.delete(q)
    # hapus ChannelState milik akun user ini
    acc_ids = [a.id for a in db.query(Account).filter_by(owner_id=uid).all()]
    if acc_ids:
        db.query(ChannelState).filter(ChannelState.account_id.in_(acc_ids)).delete(synchronize_session=False)
    # hapus akun
    accs = db.query(Account).filter_by(owner_id=uid).all()
    for a in accs:
        from app.auto_reply import AutoReplySetting, AutoReplyClaim
        db.query(AutoReplyClaim).filter_by(account_id=a.id).delete(synchronize_session=False)
        db.query(AutoReplySetting).filter_by(account_id=a.id).delete(synchronize_session=False)
        db.delete(a)
    # Remove staff assignment and anonymize internal note references before deleting the account.
    from app.discord_oauth import DiscordIdentity, DiscordLoginState, UserPlan
    db.query(UserPlan).filter_by(user_id=uid).delete(synchronize_session=False)
    db.query(DiscordLoginState).filter_by(user_id=uid).delete(synchronize_session=False)
    db.query(DiscordIdentity).filter_by(user_id=uid).delete(synchronize_session=False)
    db.query(AdminStaff).filter_by(user_id=uid).delete(synchronize_session=False)
    db.query(AdminNote).filter_by(user_id=uid).update({AdminNote.user_id: None}, synchronize_session=False)
    db.query(AdminNote).filter_by(author_id=uid).update({AdminNote.author_id: None}, synchronize_session=False)
    # Preserve support and audit history while anonymizing deleted-user references.
    db.query(SupportTicket).filter_by(user_id=uid).update({SupportTicket.user_id: None}, synchronize_session=False)
    db.query(SupportMessage).filter_by(sender_id=uid).update({SupportMessage.sender_id: None}, synchronize_session=False)
    db.query(AuditLog).filter_by(actor_id=uid).update({AuditLog.actor_id: None}, synchronize_session=False)
    # hapus UserBroadcast milik user ini
    db.query(UserBroadcast).filter_by(user_id=uid).delete(synchronize_session=False)
    _write_audit(db, user, "user_deleted", "user", uid, {"username": target.username})
    # lepas referensi user di tabel licenses (used_by FK)
    db.query(License).filter_by(used_by=uid).update({"used_by": None, "used_at": None})
    # hapus lisensi
    for ul in db.query(UserLicense).filter_by(user_id=uid).all():
        db.delete(ul)
    db.flush()
    # hapus user
    db.delete(target)
    db.commit()
    return {"ok": True}


@router.post("/admin/users/{uid}/stop")
def admin_stop_user(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Stop paksa semua query milik user tertentu."""
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    _protect_super_admin_target(user, target)
    owned = _owned_ids(db, target)
    stopped = 0
    for q in db.query(Query).filter_by(status="active").all():
        if _q_acc_ids(q) & owned:
            q.status = "stopped"
            stopped += 1
    db.commit()
    return {"ok": True, "stopped": stopped}


@router.post("/admin/stop_all")
def admin_stop_all(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Stop paksa semua query dari semua user (global)."""
    _require_owner(user)
    n = db.query(Query).filter_by(status="active").update({"status": "stopped"})
    _write_audit(db, user, "queries_stopped_globally", "query", None, {"count": n})
    db.commit()
    return {"ok": True, "stopped": n}



@router.post("/admin/users/{uid}/suspend")
def admin_suspend_user(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Suspend / unsuspend user."""
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    if target.is_admin:
        raise HTTPException(400, "Tidak bisa suspend admin")
    target.is_suspended = not target.is_suspended
    if target.is_suspended:
        owned = _owned_ids(db, target)
        for q in db.query(Query).filter_by(status="active").all():
            if _q_acc_ids(q) & owned:
                q.status = "stopped"
    _write_audit(db, user, "user_suspension_toggled", "user", uid, {"is_suspended": target.is_suspended})
    db.commit()
    return {"ok": True, "is_suspended": target.is_suspended}


@router.delete("/admin/users/{uid}/premium")
def admin_revoke_premium(uid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    if _staff_role(db, target):
        raise HTTPException(403, "Premium hanya dapat dicabut untuk pelanggan.")
    license_row = db.query(UserLicense).filter_by(user_id=uid).with_for_update().first()
    if license_row is None:
        raise HTTPException(409, "Pelanggan sudah tidak memiliki lisensi.")
    db.delete(license_row)
    from app.discord_oauth import set_user_plan
    set_user_plan(db, uid, None)
    _write_audit(db, user, "premium_revoked", "user", uid, {})
    db.commit()
    return {"ok": True}


@router.delete("/admin/keys/{kid}")
def admin_revoke_key(kid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    lic = db.query(License).filter_by(id=kid).with_for_update().first()
    if not lic:
        raise HTTPException(404, "Key tidak ditemukan")
    if lic.used_by is not None or lic.used_at is not None:
        raise HTTPException(409, "Key sudah dipakai dan disimpan dalam riwayat.")
    _write_audit(db, user, "license_key_revoked", "license", kid, {"used_by": lic.used_by})
    from app.discord_oauth import LicensePlan
    db.query(LicensePlan).filter_by(license_id=lic.id).delete(synchronize_session=False)
    db.delete(lic)
    db.commit()
    return {"ok": True}

# ─────────────────────────── admin: broadcast ───────────────────────────
@router.get("/admin/broadcast/history")
def admin_broadcast_history(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    latest = db.query(Broadcast).order_by(Broadcast.id.desc()).first()
    rows = db.query(Broadcast).filter(Broadcast.message != "").order_by(Broadcast.id.desc()).limit(20).all()
    return [{
        "id": row.id,
        "message": row.message,
        "type": row.type,
        "created_at": _iso(row.created_at),
        "active": bool(latest and latest.id == row.id and latest.message),
    } for row in rows]


@router.get("/admin/broadcast")
def admin_get_broadcast(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    bc = db.query(Broadcast).order_by(Broadcast.id.desc()).first()
    if not bc:
        return {}
    return {"message": bc.message, "type": bc.type, "created_at": _iso(bc.created_at)}


@router.post("/admin/broadcast")
def admin_set_broadcast(inp: BroadcastIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    # Simpan sebagai entri baru agar riwayat broadcast tetap tersedia.
    row = Broadcast(message=inp.message, type=inp.type)
    db.add(row)
    db.flush()
    _write_audit(db, user, "broadcast_created", "broadcast", row.id, {"type": inp.type})
    db.commit()
    return {"ok": True}


@router.delete("/admin/broadcast")
def admin_del_broadcast(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _require_admin(user, db)
    latest = db.query(Broadcast).order_by(Broadcast.id.desc()).first()
    if latest and latest.message:
        # Tombstone kosong menonaktifkan broadcast tanpa menghapus riwayat.
        latest.message = ""
        _write_audit(db, user, "broadcast_cleared", "broadcast", latest.id, {})
        db.commit()
    return {"ok": True}


# ─────────────────────────── user: broadcast (baca saja) ───────────────────────────

# === ADMIN IP BLACKLIST ===
@router.get("/admin/blacklist")
def get_blacklist(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin: raise HTTPException(403, 'Admin only')
    rows = db.query(IPBlacklist).order_by(IPBlacklist.created_at.desc()).all()
    return [{"id": r.id, "ip": r.ip, "reason": r.reason, "created_at": _iso(r.created_at)} for r in rows]

@router.post("/admin/blacklist")
def ban_ip(data: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin: raise HTTPException(403, 'Admin only')
    global _blacklist_cache
    ip = data.get("ip", "").strip()
    reason = data.get("reason", "").strip()
    if not ip:
        raise HTTPException(400, "IP tidak boleh kosong")
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        raise HTTPException(400, "Format alamat IP tidak valid")
    existing = db.query(IPBlacklist).filter_by(ip=ip).first()
    if existing:
        raise HTTPException(400, "IP sudah di-blacklist")
    row = IPBlacklist(ip=ip, reason=reason)
    db.add(row)
    db.flush()
    _write_audit(db, user, "ip_blacklisted", "ip", row.id, {"ip": ip, "reason": reason})
    db.commit()
    _blacklist_cache.add(ip)
    return {"ok": True, "ip": ip}

@router.delete("/admin/blacklist/{ip_id}")
def unban_ip(ip_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin: raise HTTPException(403, 'Admin only')
    global _blacklist_cache
    row = db.query(IPBlacklist).filter_by(id=ip_id).first()
    if not row:
        raise HTTPException(404, "IP tidak ditemukan")
    _blacklist_cache.discard(row.ip)
    _write_audit(db, user, "ip_unblacklisted", "ip", row.id, {"ip": row.ip})
    db.delete(row)
    db.commit()
    return {"ok": True}

@router.get("/broadcast")
def get_broadcast(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """User membaca broadcast: user-specific dulu, fallback ke global."""
    # Cek notif personal (belum di-dismiss)
    ubc = (
        db.query(UserBroadcast)
        .filter_by(user_id=user.id, dismissed=False)
        .order_by(UserBroadcast.id.desc())
        .first()
    )
    if ubc:
        return {"message": ubc.message, "type": ubc.type, "user_broadcast_id": ubc.id}
    # Fallback ke broadcast global
    bc = db.query(Broadcast).order_by(Broadcast.id.desc()).first()
    if not bc:
        return {}
    return {"message": bc.message, "type": bc.type}


@router.post("/broadcast/dismiss/{bc_id}")
def dismiss_user_broadcast(bc_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """User dismiss notif personal (misal: notif H-3)."""
    ubc = db.query(UserBroadcast).filter_by(id=bc_id, user_id=user.id).first()
    if ubc:
        ubc.dismissed = True
        db.commit()
    return {"ok": True}

# ─────────────────────────── admin: trigger notif H-3 manual ───────────────────────────
@router.post("/admin/trigger-expiry-notify")
def admin_trigger_expiry_notify(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Admin trigger manual cek H-3 lisensi -> buat UserBroadcast."""
    if not user.is_admin:
        raise HTTPException(403)
    from app.models import UserLicense, utcnow as _utcnow
    THREE_DAYS = 3 * 24 * 3600
    now = _utcnow()
    uls = db.query(UserLicense).filter(UserLicense.expires_at.isnot(None)).all()
    count = 0
    for ul in uls:
        secs = (ul.expires_at - now).total_seconds()
        if secs <= 0 or secs > THREE_DAYS:
            continue
        existing = db.query(UserBroadcast).filter_by(user_id=ul.user_id, dismissed=False).first()
        if existing:
            continue
        days_left = int(secs // 86400) + 1
        msg = (
            f"⚠️ Lisensi kamu akan habis dalam {days_left} hari! "
            f"Segera perpanjang agar akun tetap aktif."
        )
        db.add(UserBroadcast(user_id=ul.user_id, message=msg, type="warn"))
        count += 1
    db.commit()
    return {"ok": True, "notified": count}
# ─────────────────────────── Presence & RPC ───────────────────────────
import time as _time

class PresenceIn(BaseModel):
    discord_status: str = "online"
    discord_custom_text: str = ""
    discord_custom_emoji: str = ""
    keep_online: int = 0

class RpcIn(BaseModel):
    rpc_json: str = "{}"

@router.patch("/accounts/{aid}/presence")
async def update_presence(aid: int, inp: PresenceIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = _get_account(db, aid, user)
    if not inp.keep_online:
        # Disabling local automation must remain available without credentials.
        acc = db.query(Account).filter(
            Account.id == aid, Account.owner_id == user.id,
            Account.deleted_at.is_(None),
        ).populate_existing().with_for_update().first()
        if acc is None:
            raise HTTPException(404, "Akun ga ketemu")
        acc.keep_online = 0
        acc.discord_status = inp.discord_status
        acc.discord_custom_text = inp.discord_custom_text
        acc.discord_custom_emoji = inp.discord_custom_emoji
        db.commit()
        from app.worker import stop_gateway
        await stop_gateway(aid)
        return {"ok": True, "applied_to_discord": False}
    encrypted = acc.token_enc
    async with Discord(_dec_token(encrypted), effective_account_proxy(db, acc)) as dc:
        dc.trace_origin = 'account_presence'
        dc.trace_account_id = aid
        res = await dc.set_custom_status(inp.discord_custom_text, inp.discord_custom_emoji, inp.discord_status)
        if isinstance(res, dict) and "error" in res:
            _discord_fail(res, "Gagal simpan status Discord")
    acc = db.query(Account).filter(Account.id == aid).populate_existing().with_for_update().first()
    if acc is None or acc.deleted_at is not None or acc.token_enc != encrypted:
        raise HTTPException(409, "Akun berubah saat permintaan diproses. Muat ulang.")
    acc.discord_status = inp.discord_status
    acc.discord_custom_text = inp.discord_custom_text
    acc.discord_custom_emoji = inp.discord_custom_emoji
    acc.keep_online = inp.keep_online
    db.commit()
    from app.worker import restart_gateway, stop_gateway
    if inp.keep_online:
        await restart_gateway(aid)
    else:
        await stop_gateway(aid)
    return {"ok": True}

@router.patch("/accounts/{aid}/webhook")
async def bulk_update_webhook(aid: int, data: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = _get_account(db, aid, user)
    webhook_url = data.get("webhook_url", "").strip()
    _check_webhook(webhook_url)
    queries = db.query(Query).filter(Query.owner_id == user.id).all() if hasattr(Query, 'owner_id') else db.query(Query).all()
    owned_acc_ids = _owned_ids(db, user)
    updated = 0
    for q in db.query(Query).all():
        try:
            acc_ids = {int(t["account_id"]) for t in json.loads(q.bypass_data or "[]") if "account_id" in t}
        except Exception:
            acc_ids = set()
        if aid in acc_ids and acc_ids & owned_acc_ids:
            q.webhook_url = webhook_url
            updated += 1
    db.commit()
    return {"ok": True, "updated": updated}

@router.patch("/accounts/{aid}/rpc")
async def update_rpc(aid: int, inp: RpcIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    acc = _get_account(db, aid, user)
    _require_feature(db, user, "allow_rpc")
    try:
        json.loads(inp.rpc_json)
    except Exception:
        raise HTTPException(400, "rpc_json tidak valid")
    acc.rpc_json = inp.rpc_json
    db.commit()
    from app.worker import restart_gateway
    await restart_gateway(aid)
    return {"ok": True}

@router.get("/accounts")
def list_accounts(user: User = Depends(current_user), db: Session = Depends(get_db)):
    accs = db.query(Account).filter(Account.owner_id == user.id, Account.deleted_at.is_(None)).order_by(Account.id.asc()).all()
    result = []
    for a in accs:
        result.append({
            "id": a.id,
            "label": a.label,
            "proxy": a.proxy or "",
            "discord_username": a.discord_username or "",
            "dc_user": a.discord_username or "",
            "dc_id": getattr(a, "dc_id", "") or "",
            "dc_avatar": getattr(a, "dc_avatar", "") or "",
            "discord_status": getattr(a, "discord_status", "online") or "online",
            "discord_custom_text": getattr(a, "discord_custom_text", "") or "",
            "discord_custom_emoji": getattr(a, "discord_custom_emoji", "") or "",
            "keep_online": getattr(a, "keep_online", 0) or 0,
            "rpc_json": getattr(a, "rpc_json", "{}") or "{}",
            "avatar": getattr(a, "avatar", "") or "",
            "token_valid": a.token_valid,
            "token_checked_at": _iso(a.token_checked_at),
        })
    return result


@router.get("/accounts/{aid}/validate")
async def validate_account(aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Validasi token akun ke Discord API dan update username + avatar."""
    acc = _get_account(db, aid, user)
    encrypted = acc.token_enc
    checked_at = utcnow()
    token = _dec_token(encrypted)
    async with Discord(token, effective_account_proxy(db, acc)) as dc:
        dc.trace_origin = 'account_validate'
        dc.trace_account_id = aid
        result = await dc.me()

    code = result.get("error")
    valid = None
    changes = {}
    if is_credential_rejection(result):
        valid = False
    elif "error" not in result and result.get("id"):
        valid = True
        changes.update(discord_username=result.get("username") or acc.discord_username,
                       dc_id=str(result["id"]), dc_avatar=result.get("avatar") or "")
    if valid is not None:
        changes.update(token_valid=valid, token_checked_at=checked_at)
        # Discard a late check if the token changed or a newer check already finished.
        db.query(Account).filter(
            Account.id == aid, Account.owner_id == user.id, Account.token_enc == encrypted,
            (Account.token_checked_at.is_(None)) | (Account.token_checked_at <= checked_at)
        ).update(changes, synchronize_session=False)
        db.commit()
        db.refresh(acc)
    token_valid = valid
    error_msg = f"Discord API error: {code}" if code else None

    return {
        "id": acc.id,
        "token_valid": token_valid,
        "discord_username": acc.discord_username or "",
        "dc_id": getattr(acc, "dc_id", "") or "",
        "dc_avatar": getattr(acc, "dc_avatar", "") or "",
        "error": error_msg
    }


# ─────────────────────────── admin: logs per-user ───────────────────────────
@router.get("/admin/users/{uid}/logs")
def admin_user_logs(uid: int, limit: int = 100, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Ambil log terbaru milik user tertentu (via query yang dimilikinya)."""
    _require_admin(user, db)
    target = db.get(User, uid)
    if not target:
        raise HTTPException(404, "User tidak ditemukan")
    # Ambil semua query_id milik user ini
    owned_acc_ids = {a.id for a in db.query(Account).filter_by(owner_id=uid).all()}
    # Query milik user: query yang punya akun milik user ini di bypass_data atau auto post
    import json as _json
    all_queries = db.query(Query).all()
    owned_qids = set()
    for q in all_queries:
        try:
            targets = _json.loads(q.bypass_data or "[]")
            if any(t.get("account_id") in owned_acc_ids for t in targets):
                owned_qids.add(q.id)
        except Exception:
            pass
        # Auto Post and Bypass both persist their owning account IDs in bypass_data.
        # Do not infer ownership from channel_id: channels are shared across customers.
    if not owned_qids:
        return []
    logs = db.query(Log).filter(Log.query_id.in_(owned_qids))\
        .order_by(Log.created_at.desc()).limit(limit).all()
    return [{"id": l.id, "query_id": l.query_id, "level": l.level,
             "message": l.message,
             "created_at": l.created_at.isoformat() if l.created_at else None} for l in logs]
