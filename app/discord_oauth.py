"""Discord identity login, separate from posting accounts and credentials."""
import hashlib
import os
import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlparse

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse
from itsdangerous import URLSafeTimedSerializer, BadSignature
from sqlalchemy import String, Integer, DateTime, ForeignKey, delete
from sqlalchemy.orm import Mapped, mapped_column, Session
from sqlalchemy.exc import IntegrityError

from app.auth import current_user, hash_pw, make_token
from app.models import Base, User, get_db, utcnow
from config import SECRET

router = APIRouter()
serializer = URLSafeTimedSerializer(SECRET, salt='discord-login-result')

class DiscordIdentity(Base):
    __tablename__ = 'discord_login_identities'
    discord_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), default='')
    avatar: Mapped[str] = mapped_column(String(128), default='')

class LicensePlan(Base):
    __tablename__ = 'license_plan_labels'
    license_id: Mapped[int] = mapped_column(ForeignKey('licenses.id'), primary_key=True)
    name: Mapped[str] = mapped_column(String(16), nullable=False)

class UserPlan(Base):
    __tablename__ = 'user_plan_labels'
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    name: Mapped[str] = mapped_column(String(16), nullable=False)

PLANS = {
    'starter': (7, 10, 20, False, False, False, False),
    'pro': (30, 25, 75, True, True, True, False),
    'business': (30, 50, 150, True, True, True, True),
}

def set_user_plan(db, uid, name):
    row = db.get(UserPlan, uid)
    if name:
        if row: row.name = name
        else: db.add(UserPlan(user_id=uid, name=name))
    elif row:
        db.delete(row)

def matches_plan(license_row, name):
    spec = PLANS.get(name)
    return bool(spec and (license_row.max_accounts, license_row.max_queries, bool(license_row.allow_bypass), bool(license_row.allow_proxy), bool(license_row.allow_rpc), bool(license_row.allow_auto_reply)) == spec[1:])

class DiscordLoginState(Base):
    __tablename__ = 'discord_login_states'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey('users.id'), nullable=True)
    expires_at: Mapped[object] = mapped_column(DateTime, nullable=False)


def config():
    client = os.getenv('DISCORD_OAUTH_CLIENT_ID', '').strip()
    secret = os.getenv('DISCORD_OAUTH_CLIENT_SECRET', '').strip()
    redirect = os.getenv('DISCORD_OAUTH_REDIRECT_URI', '').strip()
    u = urlparse(redirect)
    if not (client.isdigit() and secret and u.scheme == 'https' and u.netloc and u.path == '/api/auth/discord/callback' and not u.query and not u.fragment):
        raise HTTPException(503, 'Login Discord belum dikonfigurasi.')
    return client, secret, redirect


def password_login_available(db: Session):
    try:
        config()
    except HTTPException:
        return True
    return db.query(User.id).join(DiscordIdentity, DiscordIdentity.user_id == User.id).filter(
        User.is_admin.is_(True), User.is_suspended.is_(False)
    ).first() is None


def start(db: Session, uid=None):
    client, _, redirect = config()
    nonce = secrets.token_urlsafe(32)
    db.execute(delete(DiscordLoginState).where(DiscordLoginState.expires_at < utcnow()))
    db.add(DiscordLoginState(digest=hashlib.sha256(nonce.encode()).hexdigest(), user_id=uid, expires_at=utcnow() + timedelta(minutes=10)))
    db.commit()
    url = 'https://discord.com/oauth2/authorize?' + urlencode({'client_id':client,'redirect_uri':redirect,'response_type':'code','scope':'identify','state':nonce})
    response = JSONResponse({'url':url}, headers={'Cache-Control':'no-store'})
    response.set_cookie('lepost_oauth_state', nonce, max_age=600, secure=True, httponly=True, samesite='lax', path='/api/auth/discord')
    return response

@router.post('/auth/discord/start')
def login_start(db: Session = Depends(get_db)):
    return start(db)

@router.post('/auth/discord/link')
def link_start(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if db.query(DiscordIdentity).filter_by(user_id=user.id).first():
        raise HTTPException(409, 'Akun LePost sudah terhubung ke Discord.')
    return start(db, user.id)

@router.get('/auth/discord/callback')
async def callback(request: Request, db: Session = Depends(get_db)):
    state = request.query_params.get('state','')
    cookie = request.cookies.get('lepost_oauth_state','')
    if not state or not cookie or not secrets.compare_digest(state, cookie):
        raise HTTPException(400, 'Sesi Discord tidak valid atau kedaluwarsa.')
    digest = hashlib.sha256(state.encode()).hexdigest()
    row = db.get(DiscordLoginState, digest)
    if not row or row.expires_at <= utcnow():
        raise HTTPException(400, 'Sesi Discord tidak valid atau kedaluwarsa.')
    uid = row.user_id
    # Delete atomically before contacting Discord; duplicate callbacks cannot reuse the state.
    deleted = db.execute(delete(DiscordLoginState).where(DiscordLoginState.digest == digest, DiscordLoginState.expires_at > utcnow())).rowcount
    db.commit()
    if deleted != 1:
        raise HTTPException(400, 'Sesi Discord sudah digunakan.')
    code = request.query_params.get('code','')
    if not code:
        return RedirectResponse('/masuk?discord=cancel', status_code=303, headers={'Cache-Control':'no-store'})
    client, secret, redirect = config()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), trust_env=True) as session:
            async with session.post('https://discord.com/api/v10/oauth2/token', data={'client_id':client,'client_secret':secret,'grant_type':'authorization_code','code':code,'redirect_uri':redirect}, allow_redirects=False) as result:
                if result.status != 200: raise ValueError('token exchange failed')
                data = await result.json()
            async with session.get('https://discord.com/api/v10/users/@me', headers={'Authorization':'Bearer '+data['access_token']}, allow_redirects=False) as result:
                if result.status != 200: raise ValueError('identity lookup failed')
                profile = await result.json()
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
        raise HTTPException(502, 'Discord belum dapat memverifikasi login. Coba lagi.')
    discord_id = str(profile.get('id',''))
    if not re.fullmatch(r'\d{1,32}', discord_id): raise HTTPException(502, 'Identitas Discord tidak valid.')
    identity = db.get(DiscordIdentity, discord_id)
    if uid is not None:
        user = db.get(User, uid)
        if not user or user.is_suspended: raise HTTPException(403, 'Akun tidak tersedia.')
        if identity and identity.user_id != uid: raise HTTPException(409, 'Discord sudah terhubung ke akun LePost lain.')
        existing = db.query(DiscordIdentity).filter_by(user_id=uid).first()
        if existing and existing.discord_id != discord_id: raise HTTPException(409, 'Akun sudah terhubung ke Discord lain.')
    elif identity:
        user = db.get(User, identity.user_id)
        if not user or user.is_suspended: raise HTTPException(403, 'Akun tidak tersedia.')
    else:
        # Names are never used to match existing customers or assign privileges.
        user = User(username='discord_'+discord_id+'_'+secrets.token_hex(4), password_hash=hash_pw(secrets.token_urlsafe(48)), is_admin=False, is_suspended=False)
        db.add(user)
        db.flush()
    if not identity:
        identity = DiscordIdentity(discord_id=discord_id, user_id=user.id)
        db.add(identity)
    identity.display_name = str(profile.get('global_name') or profile.get('username') or 'Discord')[:128]
    avatar = str(profile.get('avatar') or '')
    identity.avatar = avatar if re.fullmatch(r'(?:a_)?[a-f0-9]{32}', avatar) else ''
    try: db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, 'Akun Discord sudah terhubung. Silakan coba masuk lagi.')
    response = RedirectResponse('/dashboard?discord=complete', status_code=303, headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
    response.delete_cookie('lepost_oauth_state', path='/api/auth/discord', secure=True, httponly=True, samesite='lax')
    response.set_cookie('lepost_oauth_result', serializer.dumps({'uid':user.id}), max_age=60, secure=True, httponly=True, samesite='strict', path='/api/auth/discord')
    return response

@router.post('/auth/discord/complete')
def complete(request: Request, db: Session = Depends(get_db)):
    try:
        result = serializer.loads(request.cookies.get('lepost_oauth_result',''), max_age=60)
        user = db.get(User, int(result['uid']))
    except (BadSignature, ValueError, KeyError, TypeError):
        raise HTTPException(400, 'Sesi Discord kedaluwarsa. Silakan masuk lagi.')
    if not user or user.is_suspended: raise HTTPException(403, 'Akun tidak tersedia.')
    response = JSONResponse({'token':make_token(user)}, headers={'Cache-Control':'no-store'})
    response.delete_cookie('lepost_oauth_result', path='/api/auth/discord', secure=True, httponly=True, samesite='strict')
    return response
