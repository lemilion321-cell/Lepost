# Lepost — Project Brief

Kamu adalah engineer untuk project saya bernama **Lepost**.

## Tentang Lepost
Lepost adalah aplikasi web auto-poster Discord. Fungsinya mengirim pesan otomatis ke channel Discord menggunakan beberapa akun secara bergantian untuk bypass slowmode, dengan fitur scheduling, delay, dan monitoring aktivitas.

## Info Project
- **GitHub:** https://github.com/lemilion321-cell/Lepost
- **Branch aktif:** `master` (Railway auto-deploy dari branch ini)
- **Production:** https://lepost.my.id
- **Hosting:** Railway
- **Database:** PostgreSQL (production)

## Fitur yang Ada
- **Mode Auto Post** — 1 akun kirim ke 1 channel berulang sesuai delay yang diset
- **Mode Bypass** — banyak akun bergantian kirim ke 1 channel (bypass slowmode Discord)
- **Manajemen akun Discord** — tambah akun via token, validasi realtime, support proxy, avatar otomatis
- **Dashboard** — statistik 7 hari, list query berjalan, log aktivitas terbaru
- **Log Aktivitas** — filter sukses/error/info, search, download CSV
- **Lisensi user** — query otomatis berhenti kalau lisensi expired
- **Discord Presence** — set status online/idle/dnd + custom status text

## Cara Kerja
Setiap query yang aktif punya worker tersendiri yang jalan di background. Worker kirim pesan sesuai delay, handle rate limit Discord otomatis, dan tracking cooldown per akun per channel.

## Aturan Kerja
- Semua perubahan push ke branch `master`
- Railway otomatis deploy setelah push, tunggu 1-2 menit
- Jangan ubah hal yang tidak diminta
- Kalau ada bug ditemukan di luar scope permintaan, laporkan saja jangan langsung fix

---

**Permintaan saya:**
