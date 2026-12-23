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

## Pemeriksaan lengkap

Setelah dependensi terpasang, jalankan kompilasi Python, Ruff, pemeriksaan
arsitektur, pytest, dan tes dashboard dalam satu perintah.

```powershell
$env:PYTEST_ADDOPTS = "--allow-hosts=127.0.0.1,localhost,::1 -ra"
.\scripts\quality_gate.ps1 -Frontend
```

Hilangkan `-Frontend` untuk menjalankan pemeriksaan Python saja. Opsi
`-SkipTests` melewati pytest dan tes dashboard.
