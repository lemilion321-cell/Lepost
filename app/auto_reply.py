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
from app.worker import _build_activities, _load_acc_presence

log = logging.getLogger("autopost.auto_reply")


class ReplyGateway(GatewayClient):
    def __init__(self, account_id, token, proxy):
        super().__init__(token, proxy)
        self.account_id = account_id
        self.self_id = None
        self._pending = set()

    async def _handle(self, ws, data):
        event = data.get("t")
        body = data.get("d") or {}
        if event == "READY":
            self.self_id = str((body.get("user") or {}).get("id") or "")
        if event == "MESSAGE_CREATE" and self.self_id:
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
        try:
            async with Discord(self.token, self.proxy) as discord:
                channel = await discord.get_channel(channel_id)
                if channel.get("type") != 1:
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
        for task in self._pending:
            task.cancel()
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)


async def auto_reply_manager():
    gateways = {}
    try:
        while True:
            try:
                with SessionLocal() as db:
                    ids = []
                    settings = db.query(AutoReplySetting).filter_by(enabled=True).all()
                    for setting in settings:
                        account = db.get(Account, setting.account_id)
                        owner = db.get(User, account.owner_id) if account and account.deleted_at is None else None
                        if not owner or owner.is_suspended:
                            continue
                        try:
                            _require_license(db, owner)
                        except HTTPException:
                            continue
                        ids.append(setting.account_id)
                for account_id in set(gateways) - set(ids):
                    gateway, _ = gateways.pop(account_id)
                    await gateway.stop()
                for account_id in ids:
                    data = _load_acc_presence(account_id)
                    if not data:
                        if account_id in gateways:
                            await gateways.pop(account_id)[0].stop()
                        continue
                    signature = tuple(data[k] for k in ("token", "proxy", "status", "custom_text", "custom_emoji", "rpc_json"))
                    if account_id in gateways and gateways[account_id][1] == signature:
                        continue
                    if account_id in gateways:
                        await gateways.pop(account_id)[0].stop()
                    gateway = ReplyGateway(account_id, data["token"], data["proxy"])
                    gateway.update_presence(data["status"], data["custom_text"], data["custom_emoji"],
                                            _build_activities(data["rpc_json"]))
                    await gateway.start()
                    gateways[account_id] = (gateway, signature)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Auto Reply manager gagal")
            await asyncio.sleep(5)
    finally:
        await asyncio.gather(*(gateway.stop() for gateway, _ in gateways.values()),
                             return_exceptions=True)
