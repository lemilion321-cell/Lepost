"""Add nullable account removal marker. Back up production before changing schema."""
import glob
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env')
from sqlalchemy import inspect, text
from app.models import engine
from scripts.recover_deleted_queries_dec13 import snapshot_current


def main():
    if engine.dialect.name != 'postgresql' or engine.url.host not in (None, '', 'localhost', '127.0.0.1', '::1'):
        raise ValueError('Migration ini hanya untuk PostgreSQL lokal VPS.')
    with engine.connect() as connection:
        database, schema = connection.execute(text('SELECT current_database(), current_schema()')).one()
    if 'deleted_at' in {c['name'] for c in inspect(engine).get_columns('accounts', schema=schema)}:
        print('Kolom deleted_at sudah siap. Tidak ada perubahan.')
        return
    if os.geteuid() != 0:
        raise ValueError('Jalankan sebagai root untuk membuat backup dan menyiapkan kolom.')
    binaries = sorted(glob.glob('/usr/lib/postgresql/*/bin/pg_restore'), key=lambda p: int(Path(p).parents[1].name), reverse=True)
    if not binaries:
        binary = shutil.which('pg_restore')
        if not binary:
            raise ValueError('pg_restore tidak ditemukan.')
        binaries = [binary]
    backup = snapshot_current(binaries[0], database)
    print('BACKUP TERBARU:', backup)
    quote = engine.dialect.identifier_preparer.quote_identifier
    sql = f"BEGIN; SET LOCAL lock_timeout = '10s'; ALTER TABLE {quote(schema)}.{quote('accounts')} ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP; COMMIT;"
    env = {k:os.environ[k] for k in ('PATH','LANG','LC_ALL') if k in os.environ}
    subprocess.run(['runuser','-u','postgres','--','psql','-X','-v','ON_ERROR_STOP=1',
                    '--host=/var/run/postgresql','--port=' + str(engine.url.port or 5432),
                    '--dbname=' + database], input=sql, text=True, check=True, env=env,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    print('Kolom deleted_at siap. Akun, query, pesan, log dan paket tidak diubah.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('BERHENTI:', str(error) if isinstance(error,ValueError)
              else 'Persiapan gagal. Jangan restart dahulu; kirim pesan ini untuk diperiksa.', file=sys.stderr)
        sys.exit(1)
