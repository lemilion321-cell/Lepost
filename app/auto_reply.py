import time
"""Stored Auto Reply settings. Runtime delivery is intentionally separate."""
from datetime import datetime
import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth import current_user
from app.models import Account, Base, User, UserLicense, get_db, utcnow

router = APIRouter()


class AutoReplySetting(Base):
    __tablename__ = "auto_reply_settings"

    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=300, nullable=False)


class AutoReplyInput(BaseModel):
    enabled: bool
    message: str = Field(max_length=2000)
    cooldown_seconds: int = Field(default=300, ge=30, le=86400)


def _owned_account(db: Session, user: User, account_id: int) -> Account:
    account = db.get(Account, account_id)
    if not account or account.owner_id != user.id or account.deleted_at is not None:
        raise HTTPException(404, "Akun tidak ditemukan.")
    return account


def _require_license(db: Session, user: User):
    if user.is_admin:
        return
    license_row = db.query(UserLicense).filter_by(user_id=user.id).first()
    if not license_row or not license_row.allow_auto_reply or (license_row.expires_at and license_row.expires_at <= utcnow()):
        raise HTTPException(403, "Lisensi aktif diperlukan.")


@router.get("/accounts/{account_id}/auto-reply")
def get_settings(account_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _owned_account(db, user, account_id)
    setting = db.get(AutoReplySetting, account_id)
    return {
        "enabled": setting.enabled if setting else False,
        "message": setting.message if setting else "",
        "cooldown_seconds": setting.cooldown_seconds if setting else 300,
    }


@router.put("/accounts/{account_id}/auto-reply")
def save_settings(account_id: int, data: AutoReplyInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _owned_account(db, user, account_id)
    _require_license(db, user)
    message = data.message.strip()
    if data.enabled and not message:
        raise HTTPException(400, "Isi pesan balasan sebelum mengaktifkan Auto Reply.")
    setting = db.get(AutoReplySetting, account_id)
    if not setting:
        setting = AutoReplySetting(account_id=account_id)
        db.add(setting)
    setting.message = message
    setting.cooldown_seconds = data.cooldown_seconds
    setting.enabled = data.enabled
    db.commit()
    return {"ok": True}


class AutoReplyClaim(Base):
    __tablename__ = "auto_reply_claims"

    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    sender_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_message_id: Mapped[str] = mapped_column(String(32), nullable=False)
    next_reply_at: Mapped[datetime] = mapped_column(nullable=False)


def claim_reply(account_id: int, sender_id: str, message_id: str):
    """Reserve one attempt per sender and cooldown across application processes."""
    from datetime import timedelta
    from sqlalchemy.exc import IntegrityError
    from app.models import SessionLocal

    if not message_id.isdigit() or len(message_id) > 20:
        return None
    message_id = message_id.zfill(20)
    with SessionLocal() as db:
        now = utcnow()
        setting = db.get(AutoReplySetting, account_id)
        account = db.get(Account, account_id)
        if not setting or not setting.enabled or not setting.message or not account or account.deleted_at is not None:
            return None
        owner = db.get(User, account.owner_id)
        if not owner or owner.is_suspended:
            return None
        try:
            _require_license(db, owner)
        except HTTPException:
            return None
        until = now + timedelta(seconds=setting.cooldown_seconds)
        updated = db.query(AutoReplyClaim).filter(
            AutoReplyClaim.account_id == account_id,
            AutoReplyClaim.sender_id == sender_id,
            AutoReplyClaim.last_message_id < message_id,
            AutoReplyClaim.next_reply_at <= now,
        ).update({"last_message_id": message_id, "next_reply_at": until}, synchronize_session=False)
        if not updated:
            existing = db.get(AutoReplyClaim, (account_id, sender_id))
            if existing:
                db.rollback()
                return None
            db.add(AutoReplyClaim(account_id=account_id, sender_id=sender_id,
                                  last_message_id=message_id, next_reply_at=until))
        try:
            db.commit()
            return setting.message
        except IntegrityError:
            db.rollback()
            return None


from app.discord_client import Discord, GatewayClient
from app.models import SessionLocal
from app.worker import reconcile_account_gateway

log = logging.getLogger("autopost.auto_reply")


class ReplyGateway(GatewayClient):
    def __init__(self, account_id, token, proxy):
        super().__init__(token, proxy)
        self.account_id = account_id
        self.self_id = None
        self._pending = set()
        self.reply_enabled = False

    async def _handle(self, ws, data):
        event = data.get("t")
        body = data.get("d") or {}
        if event == "READY":
            self.self_id = str((body.get("user") or {}).get("id") or "")
        if event == "MESSAGE_CREATE" and self.self_id and self.reply_enabled:
            author = body.get("author") or {}
            sender_id = str(author.get("id") or "")
            channel_id = str(body.get("channel_id") or "")
            message_id = str(body.get("id") or "")
            if (not body.get("guild_id") and sender_id.isdigit() and
                    channel_id.isdigit() and message_id.isdigit() and
                    sender_id != self.self_id and not author.get("bot") and
                    not body.get("webhook_id")):
                task = asyncio.create_task(self._reply(sender_id, channel_id, message_id))
                self._pending.add(task)
                task.add_done_callback(self._pending.discard)
        await super()._handle(ws, data)

    async def _reply(self, sender_id, channel_id, message_id):
        if not self.reply_enabled or not self._running or self.terminal_code:
            return
        try:
            async with Discord(self.token, self.proxy) as discord:
                channel = await discord.get_channel(channel_id)
                if channel.get("type") != 1:
                    return
                if not self.reply_enabled or not self._running:
                    return
                message = claim_reply(self.account_id, sender_id, message_id)
                if not message:
                    return
                result = await discord._req("POST", f"/channels/{channel_id}/messages",
                                            json={"content": message, "allowed_mentions": {"parse": []}})
                if "error" in result:
                    log.warning("Auto Reply gagal untuk akun %s: status %s",
                                self.account_id, result.get("error"))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Auto Reply gagal untuk akun %s", self.account_id)

    async def stop(self):
        await super().stop()
        pending = tuple(self._pending)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def _poll_account_dm_rest(account_id: int, last_seen: dict):
    from app.models import Account, UserLicense, effective_account_proxy
    from app.api import _dec_token
    with SessionLocal() as db:
        setting = db.get(AutoReplySetting, account_id)
        if not setting or not setting.enabled or not (setting.reply_text or "").strip():
            return
        acc = db.query(Account).filter(Account.id == account_id, Account.deleted_at.is_(None)).first()
        if not acc or acc.token_valid is False:
            return
        owner = db.get(User, acc.owner_id) if hasattr(acc, "owner_id") else None
        if owner and getattr(owner, "is_suspended", False):
            return
        if owner and not getattr(owner, "is_admin", False):
            ul = db.query(UserLicense).filter_by(user_id=owner.id).first()
            if not ul or not ul.allow_auto_reply or (ul.expires_at and ul.expires_at <= utcnow()):
                return
        token = _dec_token(acc.token_enc)
        proxy = effective_account_proxy(db, acc)
        self_id = str(acc.dc_id or "")

    async with Discord(token, proxy) as dc:
        if not self_id:
            me = await dc.me()
            if isinstance(me, dict) and me.get("id"):
                self_id = str(me["id"])
        if not self_id:
            return
        dms = await dc._req("GET", "/users/@me/channels")
        if not isinstance(dms, list):
            return
        # Cek 5 DM yang baru saja menerima pesan terbaru
        recent_dms = [c for c in dms if c.get("type") == 1 and c.get("last_message_id")]
        recent_dms.sort(key=lambda c: int(c["last_message_id"]), reverse=True)
        for ch in recent_dms[:5]:
            cid = str(ch["id"])
            latest_id = str(ch["last_message_id"])
            prev_id = last_seen.get((account_id, cid))
            if prev_id is None:
                # Inisialisasi posisi pesan terakhir saat pertama kali aktif agar tidak membalas chat lama
                last_seen[(account_id, cid)] = latest_id
                continue
            if int(latest_id) <= int(prev_id):
                continue
            last_seen[(account_id, cid)] = latest_id
            msgs = await dc._req("GET", f"/channels/{cid}/messages?limit=3")
            if not isinstance(msgs, list):
                continue
            for m in reversed(msgs):
                mid = str(m.get("id") or "")
                author = m.get("author") or {}
                sid = str(author.get("id") or "")
                if not mid or int(mid) <= int(prev_id):
                    continue
                if sid == self_id or author.get("bot") or m.get("webhook_id"):
                    continue
                reply_msg = claim_reply(account_id, sid, mid)
                if reply_msg:
                    await dc._req("POST", f"/channels/{cid}/messages",
                                  json={"content": reply_msg, "allowed_mentions": {"parse": []}})


async def auto_reply_manager():
    last_seen = {}
    last_keep_alive = {}
    while True:
        try:
            with SessionLocal() as db:
                ar_ids = [row.account_id for row in db.query(AutoReplySetting).filter_by(enabled=True).all()]
                from app.models import Account
                online_ids = [row.id for row in db.query(Account).filter(
                    Account.deleted_at.is_(None),
                    Account.keep_online == 1,
                    Account.token_valid.isnot(False)
                ).all()]
            for aid in ar_ids:
                try:
                    await _poll_account_dm_rest(aid, last_seen)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("Auto Reply REST gagal untuk akun %s: %s", aid, type(exc).__name__)
            now = time.time()
            for aid in online_ids:
                if now - last_keep_alive.get(aid, 0) >= 240:
                    last_keep_alive[aid] = now
                    try:
                        from app.models import Account, effective_account_proxy
                        from app.api import _dec_token
                        with SessionLocal() as db:
                            acc = db.query(Account).filter(Account.id == aid, Account.deleted_at.is_(None)).first()
                            if acc:
                                token = _dec_token(acc.token_enc)
                                proxy = effective_account_proxy(db, acc)
                                st = acc.discord_status or "online"
                                ct = acc.discord_custom_text or ""
                                ce = acc.discord_custom_emoji or ""
                            else:
                                token = None
                        if token:
                            async with Discord(token, proxy) as dc:
                                await dc.set_custom_status(ct, ce, st)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("LEPOST_DIAG auto_reply_manager_failed exception_type=%s", type(exc).__name__)
        await asyncio.sleep(8)
