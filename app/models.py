from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from fastapi import HTTPException

from sqlalchemy import (
    String, Integer, Boolean, DateTime, ForeignKey, Text,
    create_engine, event, inspect, text, UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Mapped, mapped_column

from config import DB_URL


def utcnow() -> datetime:
    """UTC naive (sama kayak datetime.utcnow, tapi ga deprecated)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


_is_sqlite = DB_URL.startswith("sqlite")

import logging
logging.basicConfig(level=logging.INFO)
logging.info(
    "DATABASE ENGINE: %s",
    "SQLite" if _is_sqlite else "PostgreSQL"
)

engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if _is_sqlite else {},
    pool_pre_ping=True,
    **({} if _is_sqlite else {"pool_size": 20, "max_overflow": 30, "pool_timeout": 60}),
)

if _is_sqlite:
    # worker + API nulis bareng -> WAL biar ga gampang "database is locked"
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_suspended: Mapped[bool] = mapped_column(Boolean, default=False)


class Account(Base):
    __tablename__ = "accounts"
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    label: Mapped[str] = mapped_column(String(64))
    token_enc: Mapped[str] = mapped_column(Text)
    # Pending browser credentials are encrypted but never exposed to a client.
    pending_token_enc: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    token_quarantined: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("FALSE"), nullable=False)
    token_valid: Mapped[Optional[bool]] = mapped_column(Boolean)
    token_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    proxy: Mapped[str] = mapped_column(String(255), default="")
    discord_username: Mapped[str] = mapped_column(String(64), default="")
    discord_status: Mapped[str] = mapped_column(String(16), default="online")
    discord_custom_text: Mapped[str] = mapped_column(String(128), default="")
    discord_custom_emoji: Mapped[str] = mapped_column(String(64), default="")
    rpc_json: Mapped[str] = mapped_column(Text, default="{}")
    keep_online: Mapped[int] = mapped_column(Integer, default=0)
    dc_id: Mapped[str] = mapped_column(String(32), default="")
    dc_avatar: Mapped[str] = mapped_column(String(128), default="")


class Query(Base):
    __tablename__ = "queries"
    id: Mapped[int] = mapped_column(primary_key=True)
    query_type: Mapped[str] = mapped_column(String(16), default="auto")
    # JSON: [{"account_id": 1, "content": "teks"}]
    bypass_data: Mapped[str] = mapped_column(Text, default="[]")
    guild_id: Mapped[str] = mapped_column(String(32), default="")
    channel_id: Mapped[str] = mapped_column(String(32))
    channel_name: Mapped[str] = mapped_column(String(128), default="")
    content: Mapped[str] = mapped_column(Text, default="")  # dipake buat Auto Post
    embed_json: Mapped[str] = mapped_column(Text, default="{}")
    webhook_url: Mapped[str] = mapped_column(Text, default="")
    delay_min: Mapped[int] = mapped_column(Integer, default=5)
    delay_random_min: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="stopped")
    last_run: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    typing_sim: Mapped[bool] = mapped_column(Boolean, default=False)
    last_turn: Mapped[int] = mapped_column(Integer, default=0)  # giliran akun terakhir (bypass)


class ChannelState(Base):
    """Penjaga anti-dobel per akun + channel: kapan akun ini boleh kirim ke channel ini lagi.
    Disimpan di DB (bukan di memori) supaya tetap berlaku walau ada lebih dari satu proses."""
    __tablename__ = "channel_state"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    channel_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    next_allowed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    
    __table_args__ = (
        # Unique constraint: 1 akun cuma bisa punya 1 cooldown per channel
        # (bukan unique per channel, tapi unique per akun+channel!)
        UniqueConstraint('account_id', 'channel_id', name='uq_account_channel'),
    )


class Log(Base):
    __tablename__ = "logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    query_id: Mapped[Optional[int]] = mapped_column(ForeignKey("queries.id"), nullable=True, index=True)
    level: Mapped[str] = mapped_column(String(8))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    ip_address: Mapped[str] = mapped_column(String(45), unique=True, index=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    first_attempt: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    lockout_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow, index=True)


class AdminNote(Base):
    __tablename__ = "admin_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    author_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AdminStaff(Base):
    __tablename__ = "admin_staff"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(24), default="support")
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    subject: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    priority: Mapped[str] = mapped_column(String(16), default="normal")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SupportMessage(Base):
    __tablename__ = "support_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("support_tickets.id", ondelete="CASCADE"), index=True)
    sender_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    target_type: Mapped[str] = mapped_column(String(32), default="")
    target_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ip_address: Mapped[str] = mapped_column(String(45), default="")
    details_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class UserLicense(Base):
    """Masa aktif user aktif setelah redeem key."""
    __tablename__ = "user_licenses"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    max_accounts: Mapped[int] = mapped_column(Integer, default=1)
    max_queries: Mapped[int] = mapped_column(Integer, default=5)
    allow_bypass: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_dashboard: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_rpc: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_auto_reply: Mapped[bool] = mapped_column(Boolean, default=False)


class ProxyConfigurationError(HTTPException):
    def __init__(self):
        super().__init__(status_code=409,
                         detail="Konfigurasi atau izin proxy akun tidak tersedia; koneksi langsung diblokir.")


def effective_account_proxy(db, account: Account) -> str:
    """No proxy configured means direct; configured-but-unusable must fail closed."""
    if not account.proxy:
        return ""
    try:
        proxy = account.proxy.strip()
        parsed = urlsplit(proxy)
        if (parsed.scheme not in {"http", "socks4", "socks5"}
                or not parsed.hostname or not parsed.port
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or any(c.isspace() for c in proxy)):
            raise ValueError("invalid proxy")
        owner = db.get(User, account.owner_id)
        if not owner or owner.is_suspended:
            raise ValueError("unavailable owner")
        if not owner.is_admin:
            license_row = db.query(UserLicense).filter_by(user_id=account.owner_id).first()
            if (not license_row or not license_row.allow_proxy
                    or (license_row.expires_at and license_row.expires_at <= utcnow())):
                raise ValueError("unavailable entitlement")
    except (ValueError, TypeError, AttributeError):
        logging.getLogger("autopost").warning("LEPOST_DIAG proxy_configuration_blocked account_id=%s", account.id)
        raise ProxyConfigurationError() from None
    return proxy



def _migrate():
    """create_all ga nambah kolom baru ke tabel lama -> tambahin manual (data.db lama tetep aman)."""
    insp = inspect(engine)
    if "queries" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("queries")}
        with engine.begin() as con:
            if "guild_id" not in cols:
                con.execute(text("ALTER TABLE queries ADD COLUMN guild_id VARCHAR(32) NOT NULL DEFAULT ''"))
            if "typing_sim" not in cols:
                con.execute(text("ALTER TABLE queries ADD COLUMN typing_sim BOOLEAN NOT NULL DEFAULT FALSE"))
            if "last_turn" not in cols:
                con.execute(text("ALTER TABLE queries ADD COLUMN last_turn INTEGER NOT NULL DEFAULT 0"))

    if "users" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("users")}
        if "is_suspended" not in cols:
            with engine.begin() as con:
                con.execute(text("ALTER TABLE users ADD COLUMN is_suspended BOOLEAN NOT NULL DEFAULT FALSE"))

    if "licenses" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("licenses")}
        with engine.begin() as con:
            if "allow_bypass" not in cols:
                con.execute(text("ALTER TABLE licenses ADD COLUMN allow_bypass BOOLEAN NOT NULL DEFAULT FALSE"))
            if "allow_dashboard" not in cols:
                con.execute(text("ALTER TABLE licenses ADD COLUMN allow_dashboard BOOLEAN NOT NULL DEFAULT FALSE"))
            if "max_queries" not in cols and "max_channels" in cols:
                con.execute(text("ALTER TABLE licenses RENAME COLUMN max_channels TO max_queries"))
            elif "max_queries" not in cols:
                con.execute(text("ALTER TABLE licenses ADD COLUMN max_queries INTEGER NOT NULL DEFAULT 5"))

    if "user_licenses" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("user_licenses")}
        with engine.begin() as con:
            if "max_queries" not in cols and "max_channels" in cols:
                con.execute(text("ALTER TABLE user_licenses RENAME COLUMN max_channels TO max_queries"))
            elif "max_queries" not in cols:
                con.execute(text("ALTER TABLE user_licenses ADD COLUMN max_queries INTEGER NOT NULL DEFAULT 5"))


    # Preserve access for licenses issued before feature permissions existed.
    for table in ("licenses", "user_licenses"):
        if table in insp.get_table_names():
            cols = {c["name"] for c in insp.get_columns(table)}
            with engine.begin() as con:
                for feature in ("allow_proxy", "allow_rpc", "allow_auto_reply"):
                    if feature not in cols:
                        con.execute(text(f"ALTER TABLE {table} ADD COLUMN {feature} BOOLEAN NOT NULL DEFAULT TRUE"))

    if "accounts" in insp.get_table_names():
        cols = {c["name"] for c in insp.get_columns("accounts")}
        with engine.begin() as con:
            if "pending_token_enc" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN pending_token_enc TEXT NOT NULL DEFAULT ''"))
            if "token_quarantined" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN token_quarantined BOOLEAN NOT NULL DEFAULT FALSE"))
            if "deleted_at" not in cols:
                if engine.dialect.name != 'sqlite':
                    raise RuntimeError("Jalankan scripts/prepare_account_removal.py sebelum restart LePost.")
                con.execute(text("ALTER TABLE accounts ADD COLUMN deleted_at TIMESTAMP"))
            if "token_valid" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN token_valid BOOLEAN"))
            if "token_checked_at" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN token_checked_at TIMESTAMP"))
            if "discord_status" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN discord_status VARCHAR(16) NOT NULL DEFAULT 'online'"))
            if "discord_custom_text" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN discord_custom_text VARCHAR(128) NOT NULL DEFAULT ''"))
            if "discord_custom_emoji" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN discord_custom_emoji VARCHAR(64) NOT NULL DEFAULT ''"))
            if "rpc_json" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN rpc_json TEXT NOT NULL DEFAULT '{}'"))
            if "keep_online" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN keep_online INTEGER NOT NULL DEFAULT 0"))
            if "dc_id" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN dc_id VARCHAR(32) NOT NULL DEFAULT ''"))
            if "dc_avatar" not in cols:
                con.execute(text("ALTER TABLE accounts ADD COLUMN dc_avatar VARCHAR(128) NOT NULL DEFAULT ''"))

    if "logs" in insp.get_table_names():
        with engine.begin() as con:
            try:
                con.execute(text("CREATE INDEX IF NOT EXISTS ix_logs_query_id ON logs (query_id)"))
                con.execute(text("CREATE INDEX IF NOT EXISTS ix_logs_created_at ON logs (created_at)"))
            except Exception:
                pass

def init_db():
    Base.metadata.create_all(engine)
    _migrate()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
