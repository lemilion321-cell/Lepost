

@router.post("/signup")
def signup(inp: SignupIn, request: Request, db: Session = Depends(get_db)):
    """Daftar mandiri pakai key dari admin."""
    client_ip = _client_ip(request)
    # Rate limit: cegah brute-force key / spam akun
    check_rate_limit(client_ip, db)
    # Bug #1 fix: SELECT FOR UPDATE untuk hindari race condition dua request
    # dengan username berbeda tapi key sama lolos cek used_by bersamaan
    lic = db.query(License).filter_by(key=inp.key.upper()).with_for_update().first()
    if not lic:
        record_failed_login(client_ip, db)
        raise HTTPException(400, "Key tidak ditemukan")
    if lic.used_by:
        record_failed_login(client_ip, db)
        raise HTTPException(400, "Key sudah dipakai")
    if db.query(User).filter_by(username=inp.username).first():
        record_failed_login(client_ip, db)
        raise HTTPException(400, "Username sudah dipakai")
    u = User(username=inp.username, password_hash=hash_pw(inp.password))
    db.add(u)
    db.flush()
    # tandai key terpakai
    lic.used_by = u.id
    lic.used_at = utcnow()
    # buat lisensi user
    db.add(UserLicense(
        user_id=u.id,
        expires_at=utcnow() + timedelta(days=lic.days),
        max_accounts=lic.max_accounts,
        max_queries=lic.max_queries,
        allow_bypass=lic.allow_bypass,
        allow_dashboard=lic.allow_dashboard,
    ))
    db.commit()
    reset_rate_limit(client_ip, db)
    return {"token": make_token(u)}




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
RATE_LIMIT_LOCKOUT = 900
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
            remaining = int((entry.locked_until - now).total_seconds() / 60) + 1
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
    client_ip = _client_ip(request)
    check_rate_limit(client_ip, db)
    u = db.query(User).filter_by(username=inp.username).first()
    if not u or not verify_pw(inp.password, u.password_hash):
        record_failed_login(client_ip, db)
        raise HTTPException(401, "Username / password salah")
    if u.is_suspended:
        raise HTTPException(403, "Akun kamu disuspend. Hubungi admin.")
    staff_assignment = db.query(AdminStaff).filter_by(user_id=u.id).first()