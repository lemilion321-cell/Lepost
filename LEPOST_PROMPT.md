# LEPOST — Project Brief untuk Claude

## Apa itu Lepost?
Lepost adalah aplikasi web **auto-poster Discord** buatan pribadi. Fungsinya mengirim pesan otomatis ke channel Discord menggunakan beberapa akun secara bergantian (bypass slowmode), dengan fitur scheduling, delay, dan monitoring aktivitas.

---

## Info Teknis

| Item | Detail |
|------|--------|
| **GitHub** | https://github.com/lemilion321-cell/Lepost |
| **Branch aktif** | `master` |
| **Production URL** | https://lepost.my.id |
| **Hosting** | Railway (auto-deploy dari branch `master`) |
| **Database** | PostgreSQL (production), SQLite (lokal/fallback) |

---

## Tech Stack
- **Backend:** Python, FastAPI, Uvicorn
- **ORM:** SQLAlchemy
- **Frontend:** Vanilla JS + HTML + CSS (single-page app, file di `static/`)
- **Worker:** asyncio background worker per query
- **Discord:** Custom Discord client via HTTP API (bukan discord.py)
- **Auth:** JWT-based login
- **Token enkripsi:** Fernet (cryptography library)

---

## Struktur File Penting

```
lepost/
├── config.py              # Env vars & konfigurasi
├── app/
│   ├── main.py            # FastAPI app + lifespan + manager_loop
│   ├── models.py          # SQLAlchemy models + DB engine
│   ├── api.py             # Semua API routes
│   ├── auth.py            # Autentikasi (login, JWT)
│   ├── worker.py          # Background worker per query
│   └── discord_client.py  # HTTP client ke Discord API
├── static/
│   ├── index.html         # Single-page app
│   ├── app.js             # Frontend logic (versioned: ?v=28)
│   └── app.css            # Styling (versioned: ?v=3)
└── AGENTS.md              # Instruksi untuk Claude agent
```

---

## Fitur yang Sudah Ada

### Mode Auto Post
- 1 query = 1 channel, 1 akun, kirim berulang sesuai delay
- Setting delay (menit), random delay, typing simulation

### Mode Bypass
- 1 query = 1 channel, **banyak akun** bergantian
- Setiap akun punya pesan berbeda
- Anti-double post: tracking cooldown per akun per channel di DB (`ChannelState`)
- Bypass #1, #2, dst — bisa punya banyak bypass berbeda

### Manajemen Akun Discord
- Tambah akun dengan token Discord (dienkripsi Fernet di DB)
- Validasi token realtime saat input (debounce 800ms → `POST /accounts/check-token`)
- Auto-sync avatar Discord (dc_id, dc_avatar)
- Support proxy per akun (socks5/http)

### Dashboard
- Statistik 7 hari (chart sukses vs gagal)
- List "Berjalan" — max 5 item, sisanya scroll
- Log terbaru
- Jumlah query aktif (live counter)

### Log Aktivitas
- Filter: Semua / Sukses / Error / Info
- Search log
- Download CSV
- Max 200 log ditampilkan

### Lisensi
- Sistem lisensi per user
- Query otomatis berhenti kalau lisensi expired

### Discord Presence (Keep Online)
- Set status Discord (online/idle/dnd/invisible)
- Custom status text + emoji
- Via Gateway WebSocket

---

## Arsitektur Worker

Setiap query yang `status = "active"` punya 1 asyncio task (`run_query_loop`).

`manager_loop` di `main.py` jalan tiap 5 detik:
- Start worker baru kalau query active belum ada workernya
- Worker di-start dengan **stagger 5-10 detik random** antar worker (biar ga flood DB)
- Stop worker kalau query di-stop/dihapus

DB connection pool: `pool_size=20, max_overflow=30` (PostgreSQL).

Worker flow per giliran:
1. Load config query dari DB
2. Validasi token (sekali saat pertama aktif)
3. Tunggu delay
4. Kirim pesan via `_post_once()`
5. Handle slowmode 429 (auto-retry sekali, lalu cooldown)
6. Update `last_run`

---

## Cara Deploy / Push

**Semua perubahan harus di-push ke branch `master`:**
```bash
git add <file>
git commit -m "deskripsi perubahan"
git push origin master
```

Railway otomatis deploy setelah push ke `master`. Tunggu 1-2 menit.

**Setelah push, selalu update remote ref:**
```bash
git fetch origin master:refs/remotes/origin/master
```

---

## Hal Penting / Gotcha

1. **Frontend cache** — setiap ubah `app.js` atau `app.css`, bump versinya di `index.html`:
   - `app.js?v=28` → `app.js?v=29`
   - `app.css?v=3` → `app.css?v=4`

2. **Duplicate form ID** — dulu ada bug dua `<form id="form-acc">`. Sekarang dialog pakai `form-acc-dlg`.

3. **Start All bypass** — jangan start all sekaligus kalau ada banyak query, bisa flood DB. Lebih aman start satu-satu.

4. **Slowmode 7200s** — channel Discord ada slowmode 2 jam. Kalau akun baru posting, harus tunggu 2 jam sebelum bisa posting lagi di channel yang sama.

5. **Token enkripsi** — token Discord disimpan terenkripsi Fernet. Ada fallback ke plaintext untuk token lama.

6. **Branch master** — Railway track branch `master`, bukan `main`. Semua push harus ke `master`.

---

## Known Issues / Pending

- Countdown di dashboard tidak update real-time setelah klik "Reset CD"
- Form "Buat Post" belum save state ke localStorage (guild, channel, akun, delay)
- Setelah deploy, semua worker restart serentak → bisa ada spike 429 dari Discord selama 1-2 menit (normal, hilang sendiri)

---

## Cara Minta Revisi ke Claude

Paste prompt ini di awal conversation Claude baru, lalu tambahkan permintaan spesifik kamu. Contoh:

> [paste isi file ini]
> 
> Tolong fix: [deskripsi masalah / fitur yang diinginkan]

Claude akan clone/akses repo GitHub dan langsung eksekusi di branch `master`.

---

*Last updated: 2026-12-01*
