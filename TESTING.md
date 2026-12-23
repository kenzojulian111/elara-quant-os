# Panduan pengujian Elara

Jalankan perintah PowerShell berikut dari direktori utama proyek dengan Python
3.12. Gunakan lingkungan lokal khusus pengujian dan mode simulasi.

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt
$env:TRADING_MODE = "paper"
```

## Tes Python

Untuk menyertakan tes integrasi heartbeat, gunakan Redis lokal khusus pengujian.
Sesuaikan port dengan server yang berjalan. Satu tes heartbeat dilewati jika
Redis tidak tersedia. Opsi `--allow-hosts` membatasi koneksi tes ke komputer ini.

```powershell
$env:REDIS_URL = "redis://127.0.0.1:6379/0?protocol=2"
.venv/Scripts/python.exe -m pytest --allow-hosts=127.0.0.1,localhost,::1 -q -ra
```

Untuk memeriksa alur [replay CSV](README.md#mvp-scope), eksekusi simulasi,
verifikasi audit, dan API dashboard, jalankan tes berikut. Data dibuat di
direktori sementara tanpa mengirim order ke bursa.

```powershell
.venv/Scripts/python.exe -m pytest --allow-hosts=127.0.0.1,localhost,::1 -q -ra tests/test_paper_cli.py tests/test_paper_daemon_integration.py tests/test_paper_decision_report.py tests/test_trading_dashboard.py
```

## Dashboard

Gunakan Node.js dan npm dari direktori utama proyek. Tes membandingkan hasil
kompilasi TypeScript dengan JavaScript di `static/js/elara-apex-dashboard.js`.

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend test
```

Setelah mengubah TypeScript, jalankan `npm.cmd --prefix frontend run build`,
ulang tes, lalu sertakan berkas JavaScript hasil kompilasi dalam commit.

### Pratinjau terminal lokal

Jalankan perintah berikut untuk membuat dan membuka pratinjau interaktif.

```powershell
.venv/Scripts/python.exe scripts/preview_dashboard.py
Start-Process -FilePath build/preview/index.html
```

Pratinjau ini hanya bisa dibaca dan berjalan tanpa server atau akun bursa.
Grafik dan daftar pantauan memakai empat jam data simulasi dengan interval
satu menit. Pilihan `1d` dan `all` menampilkan seluruh riwayat yang tersedia.

Tekan `Ctrl+K`, ketik `HELP` lalu tekan `Enter` untuk melihat perintah.
Gunakan `Alt+1` sampai `Alt+6` untuk membuka Monitor (`MON`), Markets (`MKT`),
Decisions (`LOG`), Orders (`ORD`), System (`SYS`), dan Operations (`OPS`).
Saat grafik mendapat fokus, gunakan panah kiri dan kanan untuk menelusuri
data atau `Home` dan `End` untuk melompat ke titik pertama dan terakhir.

## Pemeriksaan lengkap

Setelah dependensi terpasang, jalankan kompilasi Python, Ruff, pemeriksaan
arsitektur, pytest, dan tes dashboard dalam satu perintah.

```powershell
$env:PYTEST_ADDOPTS = "--allow-hosts=127.0.0.1,localhost,::1 -ra"
.\scripts\quality_gate.ps1 -Frontend
```

Hilangkan `-Frontend` untuk menjalankan pemeriksaan Python saja. Opsi
`-SkipTests` melewati pytest dan tes dashboard.
