# GlowUp 90 — Upgraded Pure API + Responsive Dashboard

Panduan ini disiapkan untuk **deploy service baru** sekaligus **referensi integrasi Hermes + AI** (agar Hermes langsung tahu endpoint baru, skema JSON, autentikasi `X-API-Key`, dan memperbarui skill-nya).

---

## 1. Arsitektur & Batasan Infrastruktur (TETAP)
* **Backend**: Pure JSON API + Static Server (`app.py`, Python 3.11 stdlib-only, `ThreadingHTTPServer`, zero external dependencies).
* **Frontend**: Single-file responsive SPA (`static/index.html`) — auto-detect **Mobile / Desktop** (User-Agent + viewport + modal switcher), grafik SVG ringan, dark theme.
* **Container**: `glowup` (`python:3.11-alpine`), `mem_limit: 64m`, `TZ=Asia/Jakarta`.
* **Network**: `proxy-net` (external), static IP **`172.18.0.64:8080`** (tanpa host port mapping; diakses via Cloudflare Tunnel).
* **Data Volume**: `/home/al/glowup:/app/data` (kompatibel 100% dengan `tracker.md`, `web_state.json`, `baseline/`, dan `evidence/` yang sudah ada).

---

## 2. Cara Deploy / Upgrade Service
Di server host (folder source `glowup/`):
```bash
# Opsional: aktifkan auth write endpoint via X-API-Key
export GLOWUP_API_KEY="isi-secret-api-key-anda"

docker compose up -d --build
```
Untuk testing lokal tanpa Docker:
```bash
DATA_ROOT="./path/to/glowup-data" STATIC_DIR="./static" API_KEY="dev-key" python3 app.py
```

---

## 3. Autentikasi (`X-API-Key`)
* Jika env var `API_KEY` diisi, **semua endpoint write (`POST` dan `PUT`)** wajib menyertakan header:
  ```http
  X-API-Key: <API_KEY>
  ```
* Jika `API_KEY` kosong, server berjalan tanpa auth (mode kompatibilitas lokal).
* Di Web UI, tombol `🔑 API Key` (atau prompt otomatis saat `401`) menyimpan key di `localStorage` browser.

---

## 4. Referensi API untuk Hermes + AI (dan Smartwatch Webhook)

### Read Endpoints (`GET`)
| Endpoint | Deskripsi |
|---|---|
| `GET /api/health` | Status service (`ok`, `day`, `week`, `auth_required`) |
| `GET /api/state` | State lengkap dashboard (`progression`, `checklist`, `food`, `nutrition_history`, `weight_history`, `run_history`, `biometrics`, `log`, `weekly`) |
| `GET /api/progression` | Persentase capaian per pilar + `ai_analysis` |
| `GET /api/nutrition?days=30` | History makan harian (kkal, protein, detail item) |
| `GET /api/weight` | History timbang mingguan `W1–W12`, delta, target curve, dan foto timbangan |
| `GET /api/runs` | Running history (gabungan `tracker.md` + `web_state.json` + foto Strava + `hr_avg`/`hr_max`/`kcal`) |
| `GET /api/biometrics?days=30` | History biometrik harian (langkah, kalori aktif, tidur, HR/RHR, HRV, SpO₂, stres) + `avg_7d` |
| `GET /api/evidence` | Daftar semua foto di `evidence/` dan `baseline/` dengan `category` & `angle` |
| `GET /evidence/<file>` | Serve file foto evidence |
| `GET /baseline/<file>` | Serve file foto baseline Day 0 |

### Write Endpoints (`POST` / `PUT` — Header `X-API-Key`)

#### a. Suntik Data Makan (`POST /api/food`)
```json
{
  "date": "2026-12-10",
  "t": "19:30",
  "desc": "Ayam bakar dada + nasi + tempe",
  "kkal": 720,
  "protein": 48
}
```

#### b. Suntik Berat Badan (`POST /api/weight`)
```json
{
  "date": "2026-12-10",
  "weight": 59.35
}
```

#### c. Suntik Riwayat Lari (`POST /api/run`) — Strava / Health Connect Ready
```json
{
  "date": "2026-12-10",
  "distance_km": 5.0,
  "duration": "38:07",
  "pace": "7:37",
  "hr_avg": 158,
  "hr_max": 176,
  "kcal": 360,
  "note": "Pace stabil, negative split di km akhir",
  "source": "strava",
  "is_pr": true
}
```

#### c2. Suntik Data Biometrik Harian (`POST /api/biometrics`) — Infinix My Health → Health Connect
```json
{
  "date": "2026-12-14",
  "source": "health_connect",
  "steps": 8420,
  "distance_km": 6.1,
  "active_kcal": 410,
  "resting_hr": 62,
  "hr_avg": 74,
  "hr_max": 148,
  "hrv_ms": 58.5,
  "spo2_avg": 98.0,
  "stress_avg": 34,
  "sleep": {
    "duration_min": 405,
    "deep_min": 92,
    "light_min": 215,
    "rem_min": 83,
    "awake_min": 15,
    "bedtime": "00:35",
    "wake_time": "07:20"
  }
}
```
*(Semua field bersifat opsional dan di-merge dengan data hari yang sama. Jika `sleep.duration_min >= 360`, checklist `tidur` otomatis tercentang.)*

Sync otomatis dari file ZIP **Scheduled Export** Android Health Connect:
```bash
python3 parse_health_connect.py HealthConnectExport.zip --dry-run
python3 parse_health_connect.py HealthConnectExport.zip --push https://glowup.alindra.my.id --api-key "$GLOWUP_API_KEY"
```

#### d. Suntik Analisis & Rekomendasi AI (`POST /api/analysis`)
```json
{
  "source": "Hermes AI",
  "insights": [
    {"tag": "On Track", "tone": "G", "text": "Tren BB +0,45 kg dalam 3 hari sesuai target lean bulk."},
    {"tag": "Fokus", "tone": "A", "text": "Jaga tidur >6 jam dan konsistensi protein 120g/hari."}
  ]
}
```
*(Nilai `tone`: `"G"` hijau, `"B"` biru, `"A"` kuning/amber, `"P"` ungu, `"R"` merah.)*

#### e. Toggle / Set Checklist (`POST /api/checklist`)
```json
{
  "date": "2026-12-10",
  "key": "raga",
  "value": true
}
```

#### f. Upload Foto Evidence (`PUT /api/evidence`)
Query params:
* `name`: nama file asli (mis. `front.jpg`, `scale.jpg`, `strava_5k.png`)
* `category`: `bulan1` | `bulan2` | `bulan3` | `timbang` | `strava` | `baseline` | `lainnya`
* `date`: opsional `YYYY-MM-DD` (default hari ini)

Contoh `curl` untuk Hermes:
```bash
curl -X PUT "http://172.18.0.64:8080/api/evidence?name=scale_w2.jpg&category=timbang&date=2026-12-10" \
  -H "X-API-Key: $GLOWUP_API_KEY" \
  --data-binary @/path/to/photo.jpg
```
