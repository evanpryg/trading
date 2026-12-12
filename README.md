# STARLIGHT — Personal AI Agent

Agen pribadi yang berjalan 24/7 di laptop Windows. Anda memberi perintah lewat **bot Telegram** dalam bahasa sehari-hari. Agen ini mengelola chat Telegram, membaca sinyal trading dari grup yang dipantau, mengambil data pasar Bybit secara **read-only**, dan menguji sinyal dengan **paper trading** (simulasi). Ada juga dashboard web lokal bernama "STARLIGHT".

> **Bukan sistem trading.** Tidak ada pengiriman order, tidak ada API key Bybit, tidak ada leverage dengan uang sungguhan. Sinyal dari Telegram dianggap *klaim yang perlu diuji*, bukan fakta atau rekomendasi.

Proyek ini **terpisah** dari robot toko di `..\starlight`. Robot itu hanya dipantau secara read-only: tail `robot.log`, cek proses, dan satu GET ke `127.0.0.1:9333/json/version`. Tidak ada file robot yang diubah dan tidak ada prosesnya yang disentuh. Laporan audit Phase 1 ada di `..\STARLIGHT-AGENT-PHASE1-AUDIT.md`.

---

## 1. Status: apa yang sudah dan belum diuji

| Bagian | Status |
|---|---|
| Unit & integrasi (344 test) | ✅ lulus — `pytest` |
| Supervisor + 8 worker berjalan bersamaan (data terisolasi) | ✅ semua `running` dalam ±23 detik |
| Worker crash → restart otomatis | ✅ worker `signals` di-kill, hidup lagi dalam 18 detik |
| Satu instance saja (supervisor kedua ditolak) | ✅ |
| Stop rapi (`stop`) → tidak ada proses tersisa | ✅ |
| Pipeline sinyal: parse → validasi → duplikat → paper trade | ✅ (pesan uji, tanpa Telegram sungguhan) |
| Perintah bahasa natural → perintah (parser deterministik) | ✅ |
| Dashboard: login, 5 halaman, tampilan mobile, tanpa error konsol | ✅ |
| Robot toko tetap hidup selama semua pengujian | ✅ |
| **Login Telegram sungguhan & pengiriman pesan bot** | ❌ belum — perlu kredensial Anda |
| **Panggilan Claude API sungguhan** | ❌ belum — perlu `ant auth login` / API key |
| **Data harga sungguhan** | ✅ lewat Gate.io futures (Bybit diblokir ISP, lihat §9) |
| **Data Bybit sungguhan** | ❌ belum — `api.bybit.com` diblokir ISP (lihat §9) |
| Sleep/resume laptop sungguhan | ❌ belum — logika deteksinya diuji, kejadian aslinya belum |
| Autostart Task Scheduler | ✅ terdaftar 11 Des 2026 (`Starlight AI Core`, saat login; sudah dijalankan sekali, 8 worker `running`, bot Telegram terhubung). Setelah restart laptop yang sesungguhnya belum diamati |
| WhatsApp | ⏸ tidak dibuat (modul ada di daftar, nonaktif) |

---

## 2. Persyaratan

- Windows 10/11, Python **3.12**, [uv](https://docs.astral.sh/uv/).
- Akun Telegram + bot dari @BotFather.
- Opsional: akses Claude API. Tanpa itu, perintah dipahami lewat parser kata kunci deterministik.

## 3. Instalasi

```powershell
cd F:\02_PROJECT\Bisnis\starlight-agent
```

```powershell
uv venv --python 3.12 .venv
```

```powershell
uv pip install -e ".[dev]"
```

```powershell
Copy-Item .env.example .env
```

```powershell
.venv\Scripts\python.exe -m starlight_agent migrate
```

`.env` hanya dibaca dari folder ini, bukan dari folder induk, jadi `starlight\.env` milik toko tidak pernah ikut terbaca. `.env`, `data\`, `logs\`, dan `*.session` ada di `.gitignore`.

## 4. Konfigurasi `.env`

Isi minimal:

| Variabel | Isi |
|---|---|
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | dari https://my.telegram.org → *API development tools* |
| `TELEGRAM_BOT_TOKEN` | dari @BotFather (`/newbot`) |
| `TELEGRAM_OWNER_IDS` | ID numerik Telegram Anda. Belum tahu? Jalankan agen, kirim pesan ke bot; balasannya untuk pengguna tak dikenal menyertakan ID Anda. |
| `TELEGRAM_PHONE` | nomor untuk login pertama user-client |
| `STARLIGHT_DASHBOARD_TOKEN` | minimal 16 karakter; buat dengan perintah di bawah |

```powershell
.venv\Scripts\python.exe -c "import secrets;print(secrets.token_urlsafe(24))"
```

**Claude (opsional).** Cara yang disarankan adalah login sekali di terminal Anda sendiri:

```powershell
ant auth login
```

Alternatifnya, isi `ANTHROPIC_API_KEY`. Teks yang dikirim ke AI hanya kalimat perintah, plus teks pesan sinyal jika `STARLIGHT_AI_SIGNAL_PARSING=true`. Kredensial dan session Telegram tidak pernah dikirim. Pemakaian dibatasi `STARLIGHT_AI_MAX_CALLS_PER_DAY`.

**Login pertama user-client Telegram** (interaktif; kode OTP Anda ketik sendiri):

```powershell
.venv\Scripts\python.exe -m starlight_agent telegram-login
```

File session tersimpan di `data\telegram\`. Jangan bagikan file itu, karena siapa pun yang memegangnya bisa masuk ke akun Telegram Anda.

## 5. Menjalankan

| Tujuan | Perintah |
|---|---|
| Jalankan dengan jendela konsol (Ctrl+C = stop rapi) | `scripts\start.cmd` |
| Jalankan tanpa jendela | `wscript scripts\start-hidden.vbs` |
| Hentikan dengan rapi | `scripts\stop.cmd` |
| Lihat status worker/task/robot | `scripts\status.cmd` |
| Backup database sekarang | `scripts\backup.cmd` |
| Jalankan satu worker di depan (debug) | `.venv\Scripts\python.exe -m starlight_agent worker signals` |
| Backtest sinyal tersimpan | `.venv\Scripts\python.exe -m starlight_agent backtest --days 30` |

**Autostart saat logon** (Task Scheduler, user saat ini, tanpa hak admin). Lihat dulu apa yang akan didaftarkan:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-autostart.ps1 -DryRun
```

Daftarkan:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-autostart.ps1
```

Batalkan:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\uninstall-autostart.ps1
```

Agar benar-benar 24/7, pasang charger dan atur *Power Options* supaya laptop tidak sleep saat menutup layar. Selama berjalan, supervisor menahan sleep otomatis (`STARLIGHT_KEEP_AWAKE`). Sleep manual dan tutup layar tetap mengikuti setelan Windows.

## 6. Dashboard

Buka `http://127.0.0.1:8765` (hanya dari laptop ini, tidak ada port publik) dan login dengan `STARLIGHT_DASHBOARD_TOKEN`.

| Halaman | Isi |
|---|---|
| **Ringkasan** | worker, task, konfirmasi, sinyal hari ini, kesehatan laptop, koneksi, robot toko |
| **Komunikasi** | statistik pesan, grup dipantau (aktif/parse sinyal), kandidat spam, chat tidak aktif |
| **Sinyal** | filter grup/pair/tanggal/status, detail validasi, duplikat/konflik, hasil paper |
| **Riset trading** | harga & tren (jika Bybit terjangkau), statistik paper, kurva ekuitas, per grup |
| **Sistem** | modul on/off, konfirmasi, pengaturan runtime, akses, log & error, perintah |

Setiap perubahan dari dashboard dicatat di `audit_logs`. Tindakan yang merusak tetap harus dikonfirmasi.

## 7. Perintah Telegram

Tulis seperti biasa, misalnya:

- "tampilkan semua sinyal BTC hari ini"
- "bandingkan sinyal BTC dari grup A dan grup B"
- "berapa banyak sinyal yang mencapai target dalam simulasi minggu ini?"
- "cari chat spam" → "hapus semua chat spam" → bot meminta konfirmasi
- "status sistem", "status robot", "bantuan"

Alurnya: AI atau parser kata kunci hanya menghasilkan `{perintah, parameter}`. Setelah itu semuanya deterministik: perintah harus terdaftar, parameter divalidasi (Pydantic), izin dicek, dan perintah destruktif harus dikonfirmasi dengan tombol atau dengan mengetik **`YA <kode 6 digit>`**. Konfirmasi kedaluwarsa otomatis.

| Area | Perintah |
|---|---|
| Sistem | `system.status`, `system.health`, `system.tasks`, `system.logs`, `system.settings_get/set`, `system.module_enable/disable`*, `system.backup`, `system.whoami`, `system.help` |
| Telegram | `monitor_add/remove/list`, `search_messages`, `group_stats`, `backfill` |
| Sinyal | `signals.list`, `detail`, `analyze`, `stats`, `reparse` |
| Pasar | `market.price`, `market.overview`, `market.status` |
| Paper | `paper.stats`, `positions`, `history`, `backtest`, `reset`* |
| Robot | `robot.status` |

\* = destruktif / perlu konfirmasi. Perintah pembersihan chat (`spam_scan`, `inactive`, `find_chat`, `delete_chats`, `cleanup_spam`, `personal_scan`, `cleanup_personal`, `spam_ignore`, `chats_summary`, `sync`) disembunyikan dari bot sejak 12 Des 2026 karena Telegram sudah bersih: tidak muncul di /help, tidak bisa dipanggil lewat /perintah atau bahasa natural. Perintahnya tetap terdaftar (dashboard dan sinkronisasi berkala masih memakainya). Untuk menampilkannya lagi, hapus `hidden=True` di `modules/telegram/commands.py`. Hak akses: `owner` (dari `TELEGRAM_OWNER_IDS`) memiliki semua izin. Peran `admin` dan `viewer` sudah ada di skema. Pengguna yang tidak dikenal ditolak dan percobaannya dicatat.

## 8. Arsitektur

```
                Telegram (Anda)
                     │  bot = satu-satunya kanal perintah
           ┌─────────▼─────────┐
           │  telegram_bot     │── intent (Claude → fallback kata kunci)
           └─────────┬─────────┘      → registry: validasi, izin, konfirmasi
                     │ tasks (SQLite)
 ┌──────────┬────────┼─────────┬──────────┬──────────┬───────────┐
 core   telegram_user  signals   market     paper     monitor    dashboard
 (jadwal, (Telethon:   (parser,  (Bybit V5  (simulasi, (robot toko, (FastAPI
  backup,  chat, spam,  validasi, publik,    fee,       laptop,      127.0.0.1)
  expiry)  pantau grup) duplikat) read-only) slippage)  alert)
                     │
              data\starlight.db  (SQLite WAL, migrasi bernomor)
                     ▲
            supervisor: mutex satu instance, Job Object, heartbeat,
            restart + deteksi crash-loop, keep-awake, deteksi resume
```

- **Modular monolith, worker independen.** Satu proses per worker; crash di satu worker tidak menjatuhkan yang lain.
- **Antrean task di SQLite:** klaim atomik, retry dengan backoff, task macet dikembalikan ke antrean.
- **Outbox notifikasi:** pesan bot ditulis ke DB, lalu dikirim oleh `telegram_bot` dengan retry.
- Hanya `telegram_bot`, `telegram_user`, dan `market` yang butuh jaringan. Worker lain tetap jalan saat offline.

Struktur folder:

```
starlight-agent/
├─ starlight_agent/
│  ├─ __main__.py          CLI: migrate | supervisor | worker | stop | status | backup | telegram-login | backtest
│  ├─ config.py  db.py     pengaturan (.env), SQLite + migrasi
│  ├─ migrations/          0001_init … 0008_permissions (.sql)
│  ├─ core/                logging (redaksi secret), task queue, izin, rate limit, audit, backup, notify
│  ├─ ai/claude.py         klien Claude (structured output, kuota harian, fallback)
│  ├─ orchestrator/        registry perintah, intent, dispatch, handler
│  ├─ workers/             base worker + registry + core worker
│  ├─ supervisor/          supervisor + Windows API (mutex, Job Object, keep-awake)
│  ├─ modules/
│  │  ├─ telegram/         bot, user-client, spam, chat, pencarian, outbox
│  │  ├─ signals/          parser, validator, ekstraksi AI, engine, analitik
│  │  ├─ market/           sumber Bybit publik / DB, service, worker
│  │  ├─ paper/            engine simulasi, analitik, backtest
│  │  ├─ monitor/          robot toko (read-only), kesehatan laptop, alert
│  │  └─ system/           perintah sistem, bantuan
│  └─ dashboard/           FastAPI + static (HTML/CSS/JS tanpa build)
├─ scripts/                start/stop/status/backup + autostart
├─ tests/                  pytest (DB sementara terisolasi per test)
├─ data/  logs/            dibuat saat berjalan (gitignored)
└─ .env.example
```

## 9. Bybit diblokir di jaringan ini

Semua domain Bybit (juga OKX, KuCoin, MEXC, Binance futures) diblokir ISP di jaringan ini. Karena itu `STARLIGHT_MARKET_SOURCE=auto` (bawaan) mencoba sumber publik berurutan:

1. **Bybit** (`api.bybit.com`), dipakai lagi otomatis begitu bisa dijangkau.
2. **Gate.io USDT futures** (`api.gateio.ws`): harga kontrak perpetual, paling mirip dengan Bybit linear. Saat ini inilah yang dipakai.
3. **Binance spot** (`data-api.binance.vision`): cadangan, berupa harga spot.

Sumber yang tidak terjangkau dilewati selama 5 menit. Harga perpetual antar-bursa biasanya berbeda kurang dari ~0,1%, jadi hasil paper trading tetap representatif, tetapi tidak identik dengan Bybit. Pair yang hanya ada di Bybit tidak bisa disimulasikan. Kontrak berskala Bybit (`1000PEPEUSDT`) dikonversi otomatis. Provider yang sedang dipakai tampil di `status sistem` (info worker `market`).

Untuk memakai Bybit sungguhan (belum ada yang diuji):

1. **Proxy khusus market:** `STARLIGHT_MARKET_PROXY=http://host:port`. Proxy ini hanya dipakai oleh klien market, bukan seluruh sistem.
2. **Domain alternatif resmi Bybit** lewat `STARLIGHT_MARKET_BASE_URL`, jika domain itu terjangkau.
3. **Ganti DNS** di level Windows/router. Ini pilihan Anda, bukan sesuatu yang diubah oleh agen.

Yang dipakai hanya endpoint publik V5 (`/v5/market/*`). Kode ini tidak menerima API key Bybit sama sekali.

## 10. Keamanan

- Secret hanya ada di `.env` atau environment, tidak pernah di kode atau git. Log melewati filter yang menyamarkan token, key, dan hash.
- Izin terpisah per integrasi: Telegram (API ID/hash + bot token), Claude (key sendiri), Bybit (tanpa key).
- Dashboard hanya di `127.0.0.1`. Login memakai token, sesi memakai cookie HMAC (HttpOnly, SameSite=Strict), ada header CSRF dan CSP.
- RBAC per perintah, rate limit per pengguna, validasi Pydantic untuk semua input.
- Tindakan destruktif harus dikonfirmasi; hapus chat maksimal 50 per permintaan.
- Semua aksi tercatat di `activity_logs` dan `audit_logs`.
- Supervisor hanya boleh satu instance (mutex bernama). Worker dimatikan bersama supervisor (Job Object).
- Robot toko hanya dibaca; agen tidak pernah menulis ke foldernya atau menghentikan prosesnya.

## 11. Keterbatasan

- WhatsApp belum dibuat.
- Parser sinyal mengenali format umum (LONG/SHORT, entry/range, SL, TP1..n, leverage). Format yang tidak dikenali diserahkan ke AI hanya jika diizinkan; selain itu ditandai sebagai bukan sinyal.
- Paper trading memakai candle 1 menit. Jika SL dan TP tersentuh di candle yang sama, hasilnya dihitung konservatif (SL dulu).
- Statistik paper bukan bukti kinerja di pasar sungguhan.

## 12. Pengujian

```powershell
.venv\Scripts\python.exe -m pytest -q
```

Test memakai database sementara yang terisolasi, AI dimatikan, dan `.env` asli diabaikan. Data dan akun Anda tidak tersentuh.

## 13. Masalah umum

| Gejala | Periksa |
|---|---|
| Worker `belum dikonfigurasi` | variabel `.env` yang disebut di pesan statusnya |
| `telegram_user` tidak login | jalankan `telegram-login` sekali |
| Bot diam | `logs\telegram_bot.log`; pastikan ID Anda ada di `TELEGRAM_OWNER_IDS` |
| `start.cmd` keluar dengan kode 3 | supervisor sudah berjalan; gunakan `status.cmd` / `stop.cmd` |
| Market `unreachable` | lihat §9 |
| Log | `logs\<worker>.log` (rotasi 2 MB × 3) |
| Backup | `data\backups\` (14 terbaru disimpan, harian sekitar pukul 03.00) |
