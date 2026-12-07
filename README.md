# LePost — Final (Merged)

Gabungan UI baru (`ui_baru`) + Backend lengkap (`source_lama`).

## Struktur

```
lepost-final/
├── app/
│   ├── api.py          ← MERGED: endpoint lama + /me /signup /redeem /admin/* /broadcast
│   ├── auth.py
│   ├── discord_client.py
│   ├── models.py
│   ├── worker.py
│   └── __init__.py
├── static/
│   ├── index.html      ← UI baru (landing elegan + app dashboard)
│   ├── app.js          ← MERGED: disambungkan ke semua endpoint baru, grafik fixed
│   └── app.css         ← UI baru (tidak diubah)
├── config.py
├── main.py
├── run.py
└── requirements.txt
```

## Install & Jalankan

```bash
pip install -r requirements.txt
python run.py
# buka http://localhost:8000
```

## Variabel Lingkungan (opsional)

| Env              | Default    | Keterangan                              |
|------------------|------------|-----------------------------------------|
| `ADMIN_PASSWORD` | `admin123` | Password admin awal (ganti sebelum prod)|
| `DB_URL`         | SQLite     | URL database (SQLite / PostgreSQL)      |
| `JWT_SECRET`     | auto       | Secret token JWT                        |
| `OWNER_WA`       | -          | Nomor WA owner (tanpa +), tampil landing|
| `OWNER_TELEGRAM` | -          | Username Telegram owner                 |
| `OWNER_DISCORD`  | -          | Discord tag owner                       |

## Alur daftar user baru

1. **User** masuk melalui Discord.
2. **Admin** dapat menetapkan paket atau membuat key di Panel Admin.
3. **User** dapat memasukkan key melalui profil di dashboard.
4. Sebelum mengganti versi lama, admin menghubungkan Discord dari profil dan menguji login Discord di database yang akan dipakai.

## Endpoint baru yang ditambahkan

| Method | Path                       | Siapa      | Fungsi                        |
|--------|----------------------------|------------|-------------------------------|
| GET    | `/api/public`              | Publik     | Kontak owner dari env         |
| POST   | `/api/signup`              | Publik     | Tidak tersedia (410)          |
| GET    | `/api/me`                  | User login | Profil + masa aktif + limit   |
| POST   | `/api/redeem`              | User login | Perpanjang / upgrade key      |
| GET    | `/api/broadcast`           | User login | Baca broadcast aktif dari admin|
| GET    | `/api/admin/keys`          | Admin      | Daftar semua key              |
| POST   | `/api/admin/keys`          | Admin      | Generate key baru             |
| DELETE | `/api/admin/keys/{id}`     | Admin      | Hapus key belum terpakai      |
| GET    | `/api/admin/users`         | Admin      | Daftar semua user             |
| PATCH  | `/api/admin/users/{id}`    | Admin      | Edit masa aktif / password    |
| DELETE | `/api/admin/users/{id}`    | Admin      | Hapus user                    |
| POST   | `/api/admin/users/{id}/stop`| Admin     | Stop semua query user         |
| POST   | `/api/admin/stop_all`      | Admin      | Stop semua query global       |
| GET    | `/api/admin/broadcast`     | Admin      | Lihat broadcast aktif         |
| POST   | `/api/admin/broadcast`     | Admin      | Set broadcast baru            |
| DELETE | `/api/admin/broadcast`     | Admin      | Hapus broadcast               |

### Discord sign-in (optional)

Register an OAuth2 application in the Discord Developer Portal. Add the exact
redirect URI `https://lepost.my.id/api/auth/discord/callback`. Set the following
in the server's private systemd environment file, using the application's real
client secret (do not commit it or send it in chat):

```
DISCORD_OAUTH_CLIENT_ID=1579173846613884962
DISCORD_OAUTH_CLIENT_SECRET=<set privately on the server>
DISCORD_OAUTH_REDIRECT_URI=https://lepost.my.id/api/auth/discord/callback
```

The application requests only `identify`. Before migration, existing users
sign in with their original credentials and use **Hubungkan Discord** in the profile.
A Discord identity already linked to another account cannot be linked again.
A newly signed-in identity starts without a license and can redeem a key. Admins
can search for a Discord display name or ID and set a preset in the user editor.
New preset keys and admin assignments retain their package name. Older licenses
without a recorded package name show a generic label instead of guessing.

The database role must be able to create the new `discord_login_identities`, `discord_login_states`, `license_plan_labels`, and
`user_plan_labels` tables during startup. Take a verified backup and test
in a staging database before deployment. The landing page uses Discord login.
The legacy password endpoint is disabled once OAuth is configured and an active
admin has linked Discord. Link and test the admin account in each environment
before deploying the Discord-only landing page.
