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
| `DB_URL`         | SQLite     | URL database (SQLite / PostgreSQL)      |
| `JWT_SECRET`     | auto       | Secret token JWT                        |
| `OWNER_WA`       | -          | Nomor WA owner (tanpa +), tampil landing|
| `OWNER_TELEGRAM` | -          | Username Telegram owner                 |
| `OWNER_DISCORD`  | -          | Discord tag owner                       |

## Alur daftar user baru

1. **User** masuk melalui Discord.
2. **Pembeli** memesan melalui ticket Discord dan mengonfirmasi pembayaran.
3. **Admin** mencari nama/Discord ID di Panel Admin → Pengguna, memilih paket, memeriksa durasi, lalu menyimpan.
4. **User** melihat status paket melalui profil di dashboard. Aktivasi dan perpanjangan dilakukan admin tanpa key.
4. Sebelum mengganti versi lama, admin menghubungkan Discord dari profil dan menguji login Discord di database yang akan dipakai.

## Endpoint baru yang ditambahkan

| Method | Path                       | Siapa      | Fungsi                        |
|--------|----------------------------|------------|-------------------------------|
| GET    | `/api/public`              | Publik     | Kontak owner dari env         |
| POST   | `/api/signup`              | Publik     | Tidak tersedia (410)          |
| GET    | `/api/me`                  | User login | Profil + masa aktif + limit   |
| POST   | `/api/redeem`              | User login | Tidak tersedia (410)         |
| GET    | `/api/broadcast`           | User login | Baca broadcast aktif dari admin|
| GET    | `/api/admin/keys`          | Admin      | Legacy compatibility only    |
| POST   | `/api/admin/keys`          | Admin      | Tidak tersedia (410)         |
| DELETE | `/api/admin/keys/{id}`     | Admin      | Legacy compatibility only    |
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

The application requests only `identify`. A Discord identity already linked to another account cannot be linked again.
A newly signed-in identity starts without a license. Purchases and renewals are confirmed through Discord tickets; admins assign packages directly. Key issuance and redemption return HTTP 410. Existing licenses remain valid. Admins
can search for a Discord display name or ID and set a preset in the user editor.
New admin assignments retain their package name. Older licenses
without a recorded package name show a generic label instead of guessing.

The database role must be able to create the new `discord_login_identities`, `discord_login_states`, `license_plan_labels`, and
`user_plan_labels` tables during startup. Take a verified backup and test
in a staging database before deployment. The landing page uses Discord login.
Password login always returns HTTP 410, including when OAuth configuration is missing.
On a fresh installation, sign in with Discord and have the database operator verify the
owner's numeric Discord ID before granting the associated existing user the admin role.
An existing linked owner retains access.

### Direct package activation

Purchases, renewals, and upgrades use tickets in the LePost Discord server. The admin verifies payment and the buyer's Discord ID, then selects a package and duration in **Pengguna → Kelola paket**. Existing `UserLicense` records, expiry dates, limits, feature flags, and Discord identity associations are preserved. Customers already holding a package only need to sign in with the same linked Discord account; they do not redeem anything again. No customer, license, or historical key data is deleted by this interface migration. Historical key records remain available for administration. Preview fixtures and preview auto-login routes are outside the repository and must never be deployed.
