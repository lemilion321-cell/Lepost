"""Incident recovery: insert missing query IDs 24..62 from the Dec 7 backup.

Read-only by default. --apply first creates and verifies a fresh database dump.
Existing rows, accounts, licenses and logs are never updated or removed.
"""
import argparse
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env')
from sqlalchemy import Boolean, Integer, text
from app.models import Account, Query, SessionLocal, User, engine

EXPECTED_IDS = set(range(24, 63))
EXPECTED_ACCOUNTS = {4, 5, 6, 7, 8, 9}
OWNER_ID = 1
ESCAPES = {'t':'\t', 'n':'\n', 'r':'\r', 'b':'\b', 'f':'\f', 'v':'\v', '\\':'\\'}


def decode_copy(value):
    if value == r'\N':
        return None
    return re.sub(r'\\([0-7]{1,3}|.)', lambda m: chr(int(m[1], 8))
                  if m[1][0] in '01234567' else ESCAPES.get(m[1], m[1]), value)


def parse_queries(sql):
    columns, rows = None, {}
    for line in sql.splitlines():
        match = re.fullmatch(r'COPY (?:public\.)?queries \((.*?)\) FROM stdin;', line)
        if match:
            columns = [c.strip().strip('"') for c in match[1].split(',')]
        elif line == r'\.':
            columns = None
        elif columns:
            cells = line.split('\t')
            if len(cells) != len(columns):
                raise ValueError('Backup query row has an unexpected column count.')
            row = dict(zip(columns, map(decode_copy, cells)))
            qid = int(row['id'])
            if qid in EXPECTED_IDS:
                if qid in rows:
                    raise ValueError('Duplicate query ID inside backup.')
                rows[qid] = row
    if set(rows) != EXPECTED_IDS:
        raise ValueError('Backup must contain exactly all incident query IDs 24..62.')
    return rows


def query_payload(row):
    targets = json.loads(row['bypass_data'])
    if row.get('query_type') != 'bypass' or not targets:
        raise ValueError('Unexpected query type or empty targets; stopped without writing.')
    if {int(t['account_id']) for t in targets} != EXPECTED_ACCOUNTS:
        raise ValueError('Account targets differ from the reviewed recovery report.')
    values = {c.name: row[c.name] for c in Query.__table__.columns if c.name in row}
    values.update(status='stopped', last_run=None, last_turn=0)
    for column in Query.__table__.columns:
        value = values.get(column.name)
        if value is None:
            continue
        if isinstance(column.type, Boolean):
            if value not in ('t', 'f'):
                raise ValueError('Invalid boolean in backup.')
            values[column.name] = value == 't'
        elif isinstance(column.type, Integer):
            values[column.name] = int(value)
    return values


def validate_owner(db):
    owner = db.get(User, OWNER_ID)
    if not owner or not owner.is_admin:
        raise ValueError('Expected admin owner 1 was not found.')
    accounts = db.query(Account).filter(Account.id.in_(EXPECTED_ACCOUNTS)).all()
    if len(accounts) != len(EXPECTED_ACCOUNTS) or any(a.owner_id != OWNER_ID for a in accounts):
        raise ValueError('Account ownership changed; stopped without restoring queries.')


def restore_missing(db, rows):
    validate_owner(db)
    present = {qid for qid, in db.query(Query.id).filter(Query.id.in_(EXPECTED_IDS)).all()}
    missing = sorted(EXPECTED_IDS - present)
    payloads = [query_payload(rows[qid]) for qid in missing]
    for payload in payloads:
        db.execute(Query.__table__.insert().values(**payload))
    db.flush()
    return missing


def pg_restore_binary(backup):
    candidates = glob.glob('/usr/lib/postgresql/*/bin/pg_restore')
    if shutil.which('pg_restore'):
        candidates.append(shutil.which('pg_restore'))
    for binary in candidates:
        if subprocess.run([binary, '--list', str(backup)], capture_output=True).returncode == 0:
            return binary
    raise ValueError('No pg_restore version can read this backup.')


def snapshot_current(restore_bin, database):
    dump_bin = str(Path(restore_bin).with_name('pg_dump'))
    if not Path(dump_bin).is_file():
        raise ValueError('Matching pg_dump was not found.')
    directory = Path('/root/lepost-backups')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f')
    destination = directory / ('before-query-recovery-' + stamp + '.dump')
    # Root creates the private file; postgres only writes its inherited stdout.
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    env = {k:os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
    with os.fdopen(fd, 'wb') as output:
        subprocess.run(['runuser', '-u', 'postgres', '--', dump_bin,
                        '--host=/var/run/postgresql', '--port=' + str(engine.url.port or 5432),
                        '--format=custom', '--dbname=' + database],
                       stdout=output, stderr=subprocess.PIPE, env=env, check=True)
    if not destination.stat().st_size:
        raise ValueError('Fresh backup is empty; no restoration was performed.')
    subprocess.run([restore_bin, '--list', str(destination)], stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE, check=True)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup', default='/root/lepost-backups/database-20261207-153928.dump')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if engine.dialect.name != 'postgresql' or engine.url.host not in (None, '', 'localhost', '127.0.0.1', '::1'):
        raise ValueError('This incident recovery supports the local PostgreSQL database only.')
    if args.apply and os.geteuid() != 0:
        raise ValueError('--apply must run as root so a fresh local PostgreSQL backup can be created.')
    backup = Path(args.backup)
    restore_bin = pg_restore_binary(backup)
    sql = subprocess.check_output([restore_bin, '--data-only', '--schema=public',
                                   '--table=queries', '--file=-', str(backup)],
                                  text=True, stderr=subprocess.PIPE)
    rows = parse_queries(sql)
    for row in rows.values():
        query_payload(row)
    with SessionLocal() as db:
        validate_owner(db)
        present = {qid for qid, in db.query(Query.id).filter(Query.id.in_(EXPECTED_IDS)).all()}
        missing = sorted(EXPECTED_IDS - present)
        database = db.execute(text('SELECT current_database()')).scalar_one()
    print('QUERY YANG BELUM ADA:', missing)
    print('Status pemulihan: stopped. Query yang sudah ada tidak ditimpa.')
    if not args.apply or not missing:
        print('Belum ada penulisan database.' if missing else 'Semua ID sudah ada; tidak ada perubahan.')
        return
    snapshot = snapshot_current(restore_bin, database)
    print('BACKUP TERBARU:', snapshot)
    with SessionLocal.begin() as db:
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
        db.execute(text('LOCK TABLE accounts, queries IN SHARE ROW EXCLUSIVE MODE'))
        restored = restore_missing(db, rows)
    print('BERHASIL DIPULIHKAN:', restored)
    print('Semua query hasil pemulihan berhenti. Akun, paket, query lama dan log tidak diubah.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Never print subprocess command arguments, environment or backup content.
        print('BERHENTI:', type(error).__name__, str(error) if isinstance(error, ValueError)
              else 'Pemulihan tidak selesai. Jangan restore seluruh database; kirim pesan ini untuk diperiksa.', file=sys.stderr)
        sys.exit(1)
