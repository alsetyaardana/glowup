#!/usr/bin/env python3
"""GlowUp 90 — Pure JSON API + Static Server (stdlib only, <64MB RAM)."""
import hmac
import json
import mimetypes
import os
import re
import threading
from datetime import date, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.environ.get("DATA_ROOT", "/app/data")
STATIC = os.environ.get("STATIC_DIR", "/app/static")
API_KEY = os.environ.get("API_KEY", "").strip()
TRACKER = os.path.join(ROOT, "tracker.md")
STATE_F = os.path.join(ROOT, "web_state.json")
EVID = os.path.join(ROOT, "evidence")
BASE = os.path.join(ROOT, "baseline")
START = date(2026, 12, 1)  # Day 0
PORT = int(os.environ.get("PORT", "8080"))
MAX_UPLOAD = 12 * 1024 * 1024
TARGET_KKAL = 2450
TARGET_PROTEIN = 120
TARGET_BB_MIN = 63.0
TARGET_BB_MAX = 65.0

_STATE_LOCK = threading.Lock()

SCHEDULE = {
    0: ("Bodyweight Upper A", "Push-Up 4 · Inverted Row 4 · Pike Push-Up 3 · Diamond 3", "G"),
    1: ("Bodyweight Lower A + Core", "Squat 4 · Bulgarian 3/kaki · Glute Bridge 3 · Calf 3 · Plank + Leg Raise 3", "G"),
    2: ("Lari >=2 km (Rabu)", "Jaga streak — habis lari tambah porsi karbo + protein", "O"),
    3: ("Bodyweight Upper B (V-Taper)", "Wide Row/Pull-Up 4 · Decline Push-Up 4 · Lateral Raise 3 · Superman 3", "G"),
    4: ("Rest / Active Recovery", "Jalan santai · stretching · posture drill", "Y"),
    5: ("Bodyweight Lower B", "Bulgarian 4/kaki · SL-RDL 3/kaki · Push-Up AMRAP 3 · Hollow Body 3", "G"),
    6: ("Rest Total + Review", "Timbang rata-rata · evaluasi · ganti sarung bantal", "Y"),
}

CONF = [
    "Sapa 3 orang/hari + small talk 20–60 dtk",
    "Sapa 3 orang/hari + small talk 20–60 dtk",
    "Ngobrol 2–3 menit dengan orang sekitar",
    "Ngobrol 2–3 menit dengan orang sekitar",
    "Beri 1 komplimen tulus/hari",
    "Beri 1 komplimen tulus/hari",
    "Tanya nama 1 orang baru/hari",
    "Tanya nama 1 orang baru/hari",
    "Jeda diam 3–5 dtk di tengah percakapan",
    "Jeda diam 3–5 dtk tanpa panik",
    "Ajak ngobrol 1 orang menarik/mengintimidasi",
    "Ajak ngobrol 1 orang menarik/mengintimidasi",
]

BB_TARGET = [
    "~59,3", "~59,7", "~60,1", "60,5–61,5", "~61,2", "~61,6",
    "~62,0", "62,0–63,0", "~63,2", "~63,6", "~64,0", "63,0–65,0",
]
BB_TARGET_NUM = [59.3, 59.7, 60.1, 61.0, 61.2, 61.6, 62.0, 62.5, 63.2, 63.6, 64.0, 64.0]
PHASE = lambda w: "Fondasi" if w <= 2 else ("Akselerasi" if w <= 6 else "Optimalisasi")
MILESTONE = {
    4: "Day 30 — foto ulang + BB 60,5–61,5 kg",
    8: "Day 60 — foto ulang + cek serum pencerah",
    12: "Day 90 — foto final + perbandingan Day 0",
}


def today() -> date:
    return datetime.now().date()


def day_week(d_ref: date | None = None) -> tuple[int, int]:
    d = ((d_ref or today()) - START).days
    return d, min(max((d + 6) // 7, 1), 12)


def week_for_iso(iso: str) -> int:
    try:
        dt = date.fromisoformat(iso)
        return day_week(dt)[1]
    except ValueError:
        return 1


def load_state() -> dict:
    with _STATE_LOCK:
        try:
            with open(STATE_F, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}


def save_state(s: dict) -> None:
    with _STATE_LOCK:
        os.makedirs(os.path.dirname(STATE_F) or ".", exist_ok=True)
        tmp = STATE_F + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=1, ensure_ascii=False)
        os.replace(tmp, STATE_F)


def parse_log():
    daily_map, weekly = {}, []
    try:
        with open(TRACKER, encoding="utf-8") as f:
            for ln in f:
                s = ln.strip()
                m = re.match(r"- (D\d+) \| (\d{4}-\d{2}-\d{2}) \| (\d{6}) \| (\d)/6 \| (.*)", s)
                if m:
                    daily_map[m[1]] = {
                        "id": m[1], "date": m[2], "code": m[3],
                        "score": int(m[4]), "note": m[5].strip(),
                    }
                mw = re.match(r"- (W\d+) \| ([^|]+) \| ([^|]+) \| ([^|]+) \| ([^|]+) \| ?(.*)", s)
                if mw:
                    weekly.append({
                        "id": mw[1], "fase": mw[2].strip(), "bb_target": mw[3].strip(),
                        "bb_actual": mw[4].strip(), "compliance": mw[5].strip(), "note": mw[6].strip(),
                    })
    except FileNotFoundError:
        pass
    daily = sorted(daily_map.values(), key=lambda x: x["date"])
    return daily, weekly


def streak(daily: list[dict]) -> int:
    days = {e["date"] for e in daily if e["score"] >= 5}
    n, d = 0, today()
    if d.isoformat() not in days:
        d -= timedelta(days=1)
    while d.isoformat() in days:
        n += 1
        d -= timedelta(days=1)
    return n


def classify_evidence(name: str) -> str:
    low = name.lower()
    if any(k in low for k in ("timbang", "scale", "weigh")):
        return "timbang"
    if any(k in low for k in ("strava", "lari", "run", "pace")):
        return "strava"
    if any(k in low for k in ("day0", "before")):
        return "baseline"
    if any(k in low for k in ("bulan1", "b1_", "day30", "d30")):
        return "bulan1"
    if any(k in low for k in ("bulan2", "b2_", "day60", "d60")):
        return "bulan2"
    if any(k in low for k in ("bulan3", "b3_", "day90", "d90", "after")):
        return "bulan3"
    return "lainnya"


def detect_angle(name: str) -> str:
    low = name.lower()
    if "front" in low:
        return "Front"
    if "34" in low or "tilt" in low:
        return "3/4"
    if "side" in low:
        return "Side"
    if "back" in low:
        return "Back"
    return ""


def list_evidence() -> list[dict]:
    out = []
    if os.path.isdir(EVID):
        for fn in sorted(os.listdir(EVID), reverse=True):
            if fn.startswith("."):
                continue
            p = os.path.join(EVID, fn)
            if not os.path.isfile(p):
                continue
            out.append({
                "name": fn,
                "size": os.path.getsize(p),
                "url": "/evidence/" + fn,
                "date": fn[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", fn) else "",
                "category": classify_evidence(fn),
                "angle": detect_angle(fn),
            })
    if os.path.isdir(BASE):
        for fn in sorted(os.listdir(BASE)):
            if fn.startswith("."):
                continue
            p = os.path.join(BASE, fn)
            if not os.path.isfile(p):
                continue
            out.append({
                "name": fn,
                "size": os.path.getsize(p),
                "url": "/baseline/" + fn,
                "date": START.isoformat(),
                "category": "baseline",
                "angle": detect_angle(fn),
                "is_baseline": True,
            })
    return out


def checklist_today(st: dict | None = None) -> list[dict]:
    st = st if st is not None else load_state()
    _, w = day_week()
    wd = today().weekday()
    title, _, _ = SCHEDULE[wd]
    items = [
        {"key": "skincare_pagi", "label": "Skincare pagi — Kaff -> gel -> SPF 2 jari", "pillar": "G"},
        {"key": "hygiene", "label": "Hygiene — mandi, gigi, deo, rambut", "pillar": "G"},
        {"key": "timbang", "label": "Timbang pagi (habis toilet, sebelum makan)", "pillar": "R"},
        {"key": "raga", "label": f"Raga — {title}", "pillar": "R"},
        {"key": "diet", "label": "Diet — protein ~120 g, surplus, NO minuman manis", "pillar": "R"},
        {"key": "confidence", "label": f"Confidence W{w} — {CONF[w - 1]}", "pillar": "C"},
        {"key": "posture", "label": "Posture drill 5–10 mnt (dead bug, bridge, wall angel)", "pillar": "C"},
        {"key": "skincare_malam", "label": "Skincare malam — cuci + moisturizer, rambut kering", "pillar": "G"},
        {"key": "tidur", "label": "Layar off, tidur >6–8 jam", "pillar": "E"},
    ]
    if wd == 6:
        items += [
            {"key": "sarung", "label": "Sarung bantal + handuk muka diganti", "pillar": "G"},
            {"key": "review", "label": "Weekly review (BB avg, jerawat, budget)", "pillar": "E"},
        ]
    day_st = st.get(today().isoformat(), {})
    for it in items:
        it["done"] = bool(day_st.get(it["key"]))
    return items


def food_today(st: dict | None = None) -> dict:
    st = st if st is not None else load_state()
    items = st.get(today().isoformat(), {}).get("food", [])
    return {
        "items": items,
        "kkal": sum(i.get("kkal", 0) for i in items),
        "protein": sum(i.get("protein", 0) for i in items),
        "target_kkal": TARGET_KKAL,
        "target_protein": TARGET_PROTEIN,
    }


def nutrition_history(st: dict | None = None, days: int = 30) -> list[dict]:
    st = st if st is not None else load_state()
    out = []
    for dt in sorted(k for k in st.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k)):
        items = st[dt].get("food", [])
        if not items:
            continue
        kkal = sum(i.get("kkal", 0) for i in items)
        prot = sum(i.get("protein", 0) for i in items)
        d_num = day_week(date.fromisoformat(dt))[0]
        out.append({
            "date": dt,
            "day": f"D{d_num:02d}",
            "kkal": kkal,
            "protein": prot,
            "pct_kkal": round(kkal / TARGET_KKAL * 100),
            "pct_protein": round(prot / TARGET_PROTEIN * 100),
            "items": items,
        })
    return out[-days:]


def weight_history(st: dict | None = None, evid: list[dict] | None = None) -> dict:
    st = st if st is not None else load_state()
    evid = evid if evid is not None else list_evidence()
    scale_photos = [e for e in evid if e["category"] == "timbang"]

    entries = []
    for dt in sorted(k for k in st.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k)):
        w_val = st[dt].get("weight")
        if isinstance(w_val, (int, float)):
            wk = week_for_iso(dt)
            entries.append({"date": dt, "week": wk, "weight": float(w_val)})

    by_week = {}
    for e in entries:
        by_week[e["week"]] = e

    weeks = []
    prev_w = None
    for i in range(12):
        wk = i + 1
        rec = by_week.get(wk)
        actual = rec["weight"] if rec else None
        delta = round(actual - prev_w, 2) if (actual is not None and prev_w is not None) else None
        if actual is not None:
            prev_w = actual
        photo = next((p for p in scale_photos if f"w{wk}" in p["name"].lower() or (rec and p["date"] == rec["date"])), None)
        weeks.append({
            "week": wk,
            "target": BB_TARGET[i],
            "target_num": BB_TARGET_NUM[i],
            "actual": actual,
            "date": rec["date"] if rec else None,
            "delta": delta,
            "photo_url": photo["url"] if photo else None,
        })

    base_w = entries[0]["weight"] if entries else 58.9
    latest_w = entries[-1]["weight"] if entries else base_w
    pct = min(100, max(0, round((latest_w - base_w) / (TARGET_BB_MIN - base_w) * 100))) if TARGET_BB_MIN > base_w else 0

    return {
        "baseline_kg": base_w,
        "latest_kg": latest_w,
        "delta_total": round(latest_w - base_w, 2),
        "target_min": TARGET_BB_MIN,
        "target_max": TARGET_BB_MAX,
        "pct_to_target": pct,
        "entries": entries,
        "weeks": weeks,
        "photos": scale_photos,
    }


def _parse_pace_sec(pace: str) -> int:
    m = re.match(r"(\d+):(\d{2})", pace or "")
    return int(m[1]) * 60 + int(m[2]) if m else 9999


def run_history(st: dict | None = None, evid: list[dict] | None = None) -> dict:
    st = st if st is not None else load_state()
    evid = evid if evid is not None else list_evidence()
    strava_photos = [e for e in evid if e["category"] == "strava"]

    runs_by_key = {}
    # 1. Parse runs from tracker.md
    if os.path.isfile(TRACKER):
        with open(TRACKER, encoding="utf-8") as f:
            for ln in f:
                s = ln.strip()
                m = re.match(r"- (D\d+) \| (\d{4}-\d{2}-\d{2}) \| [^|]+ \| [^|]+ \| (.*)", s)
                if not m:
                    continue
                d_id, dt, note = m[1], m[2], m[3]
                if "LARI" not in note.upper():
                    continue
                if "3?1111?" in s:
                    # Still extract distance/time if final line doesn't repeat all details
                    pass
                dist_m = re.search(r"(\d+[.,]\d+)\s*km|(\d+)K", note, re.I)
                dur_m = re.search(r"(\d{1,2}:\d{2})(?::\d{2})?", note)
                pace_m = re.search(r"pace\s*(\d{1,2}:\d{2})", note, re.I)
                dist = float((dist_m[1] or dist_m[2]).replace(",", ".")) if dist_m else 5.0
                dur = dur_m[0] if dur_m else "-"
                pace = pace_m[1] if pace_m else "-"
                existing = runs_by_key.get(dt, {})
                runs_by_key[dt] = {
                    "id": d_id,
                    "date": dt,
                    "distance_km": dist,
                    "duration": dur if dur != "-" else existing.get("duration", "-"),
                    "pace": pace if pace != "-" else existing.get("pace", "-"),
                    "note": note,
                    "source": "tracker",
                    "is_pr": "PR" in note.upper(),
                }

    # 2. Merge runs injected into web_state.json (Hermes / Smartwatch API)
    for dt in sorted(k for k in st.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k)):
        for idx, r in enumerate(st[dt].get("runs", [])):
            key = f"{dt}_{idx}" if dt in runs_by_key and r.get("source") != "tracker" else dt
            runs_by_key[key] = {
                "id": r.get("id") or f"D{day_week(date.fromisoformat(dt))[0]:02d}",
                "date": dt,
                "distance_km": float(r.get("distance_km", 0)),
                "duration": r.get("duration", "-"),
                "pace": r.get("pace", "-"),
                "note": r.get("note", ""),
                "source": r.get("source", "strava"),
                "is_pr": bool(r.get("is_pr", False)),
                "hr_avg": r.get("hr_avg"),
                "hr_max": r.get("hr_max"),
                "kcal": r.get("kcal"),
                "screenshot": r.get("screenshot"),
            }

    runs = sorted(runs_by_key.values(), key=lambda x: x["date"], reverse=True)
    for r in runs:
        if not r.get("screenshot"):
            ph = next((p for p in strava_photos if p["date"] == r["date"]), None)
            r["screenshot"] = ph["url"] if ph else None

    best_pr = None
    valid_pace = [r for r in runs if _parse_pace_sec(r.get("pace", "")) < 9999]
    if valid_pace:
        best_pr = min(valid_pace, key=lambda r: _parse_pace_sec(r["pace"]))
        best_pr["is_pr"] = True

    has_bio = any(
        isinstance(st[k].get("biometrics"), dict) and bool(st[k]["biometrics"])
        for k in st.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k)
    )
    total_km = round(sum(r["distance_km"] for r in runs), 2)
    return {
        "total_runs": len(runs),
        "total_km": total_km,
        "best_pr": best_pr,
        "smartwatch_status": "health_connect_synced" if has_bio else "health_connect_ready",
        "runs": runs,
        "photos": strava_photos,
    }


def _avg(vals: list[float | int]) -> float | int | None:
    clean = [v for v in vals if isinstance(v, (int, float))]
    if not clean:
        return None
    val = sum(clean) / len(clean)
    return round(val, 1) if isinstance(clean[0], float) else round(val)


def biometrics_history(st: dict | None = None, days: int = 30) -> dict:
    st = st if st is not None else load_state()
    items = []
    for dt in sorted(k for k in st.keys() if re.match(r"^\d{4}-\d{2}-\d{2}$", k)):
        bio = st[dt].get("biometrics")
        if not isinstance(bio, dict) or not bio:
            continue
        sleep = bio.get("sleep") if isinstance(bio.get("sleep"), dict) else {}
        d_num = day_week(date.fromisoformat(dt))[0]
        items.append({
            "date": dt,
            "day": f"D{d_num:02d}",
            "source": bio.get("source", "health_connect"),
            "steps": bio.get("steps"),
            "distance_km": bio.get("distance_km"),
            "active_kcal": bio.get("active_kcal"),
            "resting_hr": bio.get("resting_hr"),
            "hr_avg": bio.get("hr_avg"),
            "hr_max": bio.get("hr_max"),
            "hrv_ms": bio.get("hrv_ms"),
            "spo2_avg": bio.get("spo2_avg"),
            "stress_avg": bio.get("stress_avg"),
            "stress_max": bio.get("stress_max"),
            "sleep": {
                "duration_min": sleep.get("duration_min"),
                "deep_min": sleep.get("deep_min"),
                "light_min": sleep.get("light_min"),
                "rem_min": sleep.get("rem_min"),
                "awake_min": sleep.get("awake_min"),
                "bedtime": sleep.get("bedtime"),
                "wake_time": sleep.get("wake_time"),
                "nap_min": sleep.get("nap_min"),
            } if sleep else None,
            "updated_at": bio.get("updated_at"),
        })
    recent = items[-days:]
    last7 = items[-7:]
    latest = items[-1] if items else None
    return {
        "has_data": bool(items),
        "count": len(items),
        "latest": latest,
        "avg_7d": {
            "steps": _avg([i["steps"] for i in last7]),
            "active_kcal": _avg([i["active_kcal"] for i in last7]),
            "distance_km": _avg([i["distance_km"] for i in last7]),
            "resting_hr": _avg([i["resting_hr"] for i in last7]),
            "hr_avg": _avg([i["hr_avg"] for i in last7]),
            "hrv_ms": _avg([i["hrv_ms"] for i in last7]),
            "spo2_avg": _avg([i["spo2_avg"] for i in last7]),
            "sleep_min": _avg([i["sleep"]["duration_min"] for i in last7 if i.get("sleep")]),
        },
        "items": recent,
    }


def progression_stats(st: dict, daily: list[dict], nut: list[dict], wt: dict, rn: dict, bio: dict | None = None) -> dict:
    bio = bio if bio is not None else biometrics_history(st)
    d, _ = day_week()
    timeline_pct = round(max(min(d, 90), 0) / 90 * 100)
    scored = [e for e in daily if e["id"] != "D00"]
    compliance_pct = round(sum(e["score"] for e in scored) / (len(scored) * 6) * 100) if scored else 0
    avg_score = round(sum(e["score"] for e in scored) / len(scored), 1) if scored else 0

    full_nut = [n for n in nut if n["date"] != today().isoformat()]
    last3 = full_nut[-3:] if full_nut else nut[-3:]
    nut_3d_pct = round(sum(min(n["pct_protein"], 120) for n in last3) / (len(last3) * 100) * 100) if last3 else 0
    nut_3d_kkal = round(sum(n["kkal"] for n in last3) / len(last3)) if last3 else 0
    nut_3d_prot = round(sum(n["protein"] for n in last3) / len(last3)) if last3 else 0
    nut_all_pct = round(sum(n["pct_kkal"] for n in full_nut) / len(full_nut)) if full_nut else 0

    day_keys = [k for k in sorted(st.keys()) if re.match(r"^\d{4}-\d{2}-\d{2}$", k) and k != today().isoformat()]
    skincare_ok = sum(1 for k in day_keys if st[k].get("skincare_pagi") or st[k].get("skincare_malam"))
    skincare_pct = round(skincare_ok / len(day_keys) * 100) if day_keys else 0
    sleep_ok = sum(1 for k in day_keys if st[k].get("tidur") is True)
    sleep_pct = round(sleep_ok / len(day_keys) * 100) if day_keys else 0
    sleep_detail = f"{sleep_pct}% hari memenuhi target tidur"
    bio_sleep_days = [i for i in bio["items"] if i.get("sleep") and isinstance(i["sleep"].get("duration_min"), (int, float))]
    if bio_sleep_days:
        ok_bio = sum(1 for i in bio_sleep_days if i["sleep"]["duration_min"] >= 360)
        sleep_pct = round(ok_bio / len(bio_sleep_days) * 100)
        avg_h = round((bio["avg_7d"]["sleep_min"] or 0) / 60, 1)
        sleep_detail = f"Avg 7H {avg_h} jam · {sleep_pct}% >=6 jam"

    custom_ai = st.get("_meta", {}).get("ai_analysis")
    if custom_ai and isinstance(custom_ai, dict):
        ai_analysis = custom_ai
    else:
        insights = [
            {
                "tag": "On Track" if wt["delta_total"] > 0 else "Baseline",
                "tone": "G",
                "text": f"Tren BB {wt['baseline_kg']} -> {wt['latest_kg']} kg ({wt['delta_total']:+.2f} kg), sejalan dengan target lean bulk.",
            },
            {
                "tag": "Nutrisi 3D",
                "tone": "B",
                "text": f"Rata-rata 3 hari terakhir: {nut_3d_kkal:,} kkal & {nut_3d_prot}g protein ({nut_3d_pct}% target).",
            },
        ]
        if rn.get("best_pr"):
            pr = rn["best_pr"]
            insights.append({
                "tag": "PR Lari",
                "tone": "G",
                "text": f"Best 5K PR {pr['duration']} (pace {pr['pace']}/km) — melampaui target minimal >= 2 km.",
            })
        if bio.get("latest"):
            lb = bio["latest"]
            parts = []
            if lb.get("steps") is not None:
                parts.append(f"{lb['steps']:,} langkah")
            if lb.get("active_kcal") is not None:
                parts.append(f"{lb['active_kcal']} kkal aktif")
            if lb.get("resting_hr") is not None or lb.get("hr_avg") is not None:
                parts.append(f"HR {lb.get('resting_hr') or lb.get('hr_avg')} bpm")
            if lb.get("hrv_ms") is not None:
                parts.append(f"HRV {lb['hrv_ms']} ms")
            if lb.get("sleep") and lb["sleep"].get("duration_min"):
                dm = lb["sleep"]["duration_min"]
                parts.append(f"tidur {dm // 60}j {dm % 60}m")
            if parts:
                insights.append({
                    "tag": "Biometrik",
                    "tone": "P",
                    "text": f"Data {lb['date']} ({lb['source']}): " + " · ".join(parts) + ".",
                })
        insights.append({
            "tag": "Fokus",
            "tone": "A",
            "text": f"Kepatuhan {compliance_pct}% (streak {streak(daily)} hari). Pertahankan tidur >6 jam & surplus konsisten.",
        })
        ai_analysis = {"source": "Auto Analytics (Hermes Ready)", "insights": insights}

    return {
        "timeline_pct": timeline_pct,
        "weight_pct": wt["pct_to_target"],
        "compliance_pct": compliance_pct,
        "avg_score": avg_score,
        "nutrition_3d_pct": min(100, nut_3d_pct),
        "nutrition_3d_kkal": nut_3d_kkal,
        "nutrition_3d_prot": nut_3d_prot,
        "pillars": [
            {"label": "Raga & Lari", "pct": min(250, round((rn["best_pr"]["distance_km"] / 2.0 * 100)) if rn.get("best_pr") else 0), "detail": f"PR {rn['best_pr']['duration']} ({rn['best_pr']['pace']}/km)" if rn.get("best_pr") else "Belum ada lari", "tone": "G"},
            {"label": "Nutrisi Surplus", "pct": min(100, nut_all_pct), "detail": f"{nut_all_pct}% avg -> {min(100, nut_3d_pct)}% di 3 hari terakhir", "tone": "B"},
            {"label": "Skincare & Hygiene", "pct": skincare_pct, "detail": f"{skincare_pct}% konsistensi tercatat", "tone": "P"},
            {"label": "Tidur (>6 jam)", "pct": sleep_pct, "detail": sleep_detail, "tone": "A"},
        ],
        "ai_analysis": ai_analysis,
    }


def state() -> dict:
    d, w = day_week()
    st = load_state()
    daily, weekly = parse_log()
    evid = list_evidence()
    nut = nutrition_history(st)
    wt = weight_history(st, evid)
    rn = run_history(st, evid)
    bio = biometrics_history(st)
    prog = progression_stats(st, daily, nut, wt, rn, bio)
    wd = today().weekday()
    return {
        "day": d,
        "week": w,
        "phase": PHASE(w),
        "date": today().isoformat(),
        "total": 90,
        "pct": round(max(min(d, 90), 0) / 90 * 100),
        "auth_required": bool(API_KEY),
        "schedule": {"title": SCHEDULE[wd][0], "detail": SCHEDULE[wd][1], "color": SCHEDULE[wd][2]},
        "misi": CONF[w - 1],
        "bb_target": BB_TARGET[w - 1],
        "milestone": MILESTONE.get(w) if today().isoformat() == str(START + timedelta(days=d)) and d in (30, 60, 90) else None,
        "milestone_week": MILESTONE.get(w),
        "streak": streak(daily),
        "checklist": checklist_today(st),
        "misr12": [
            {"w": i + 1, "conf": CONF[i], "bb": BB_TARGET[i], "phase": PHASE(i + 1),
             "milestone": MILESTONE.get(i + 1), "current": (i + 1) == w}
            for i in range(12)
        ],
        "log": daily[-14:][::-1],
        "weekly": weekly,
        "food": food_today(st),
        "nutrition_history": nut,
        "weight_history": wt,
        "run_history": rn,
        "biometrics": bio,
        "progression": prog,
    }


class H(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=STATIC, **k)

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _check_auth(self) -> bool:
        if not API_KEY:
            return True
        provided = self.headers.get("X-API-Key", "").strip()
        if provided and hmac.compare_digest(provided, API_KEY):
            return True
        self._json({"error": "unauthorized", "detail": "Valid X-API-Key header required"}, 401)
        return False

    def _read_json(self, limit=65536):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            self._json({"error": "invalid content length"}, 413 if n > limit else 400)
            return None
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            self._json({"error": "invalid json"}, 400)
            return None

    def _serve_file(self, folder: str, rel: str):
        fn = os.path.basename(rel)
        fp = os.path.join(folder, fn)
        if not os.path.isfile(fp):
            return self._json({"error": "not found"}, 404)
        ct = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        with open(fp, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p == "/api/health":
            d, w = day_week()
            return self._json({"ok": True, "day": d, "week": w, "auth_required": bool(API_KEY)})
        if p == "/api/state":
            return self._json(state())
        if p == "/api/progression":
            st = load_state()
            daily, _ = parse_log()
            evid = list_evidence()
            return self._json(progression_stats(st, daily, nutrition_history(st), weight_history(st, evid), run_history(st, evid), biometrics_history(st)))
        if p == "/api/biometrics":
            days = int(parse_qs(u.query).get("days", ["30"])[0] or 30)
            return self._json(biometrics_history(days=days))
        if p == "/api/nutrition":
            days = int(parse_qs(u.query).get("days", ["30"])[0] or 30)
            return self._json({"items": nutrition_history(days=days), "target_kkal": TARGET_KKAL, "target_protein": TARGET_PROTEIN})
        if p == "/api/weight":
            return self._json(weight_history())
        if p == "/api/runs":
            return self._json(run_history())
        if p == "/api/evidence":
            return self._json(list_evidence())
        if p == "/api/food":
            return self._json(food_today())
        if p.startswith("/evidence/"):
            return self._serve_file(EVID, p[len("/evidence/"):])
        if p.startswith("/baseline/"):
            return self._serve_file(BASE, p[len("/baseline/"):])
        return super().do_GET()

    def do_POST(self):
        if not self._check_auth():
            return
        p = urlparse(self.path).path
        body = self._read_json()
        if body is None:
            return
        dt = str(body.get("date") or today().isoformat())[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
            return self._json({"error": "invalid date (YYYY-MM-DD)"}, 400)

        st = load_state()
        if p == "/api/checklist":
            day = st.setdefault(dt, {})
            key = str(body.get("key", ""))[:40]
            if not key:
                return self._json({"error": "key required"}, 400)
            day[key] = (not day.get(key)) if body.get("value") is None else bool(body["value"])
            save_state(st)
            return self._json({"ok": True, "date": dt, "key": key, "done": day[key]})

        if p == "/api/food":
            desc = str(body.get("desc", "")).strip()
            if not desc:
                return self._json({"error": "desc required"}, 400)
            entry = {
                "t": str(body.get("t") or datetime.now().strftime("%H:%M"))[:20],
                "desc": desc[:200],
                "kkal": int(body.get("kkal", 0)),
                "protein": int(body.get("protein", 0)),
            }
            st.setdefault(dt, {}).setdefault("food", []).append(entry)
            save_state(st)
            return self._json({"ok": True, "date": dt, "entry": entry})

        if p == "/api/weight":
            try:
                w_val = round(float(body["weight"]), 2)
            except (KeyError, TypeError, ValueError):
                return self._json({"error": "numeric weight required"}, 400)
            st.setdefault(dt, {})["weight"] = w_val
            save_state(st)
            return self._json({"ok": True, "date": dt, "weight": w_val})

        if p == "/api/run":
            try:
                dist = round(float(body["distance_km"]), 2)
            except (KeyError, TypeError, ValueError):
                return self._json({"error": "numeric distance_km required"}, 400)
            entry = {
                "distance_km": dist,
                "duration": str(body.get("duration", "-"))[:20],
                "pace": str(body.get("pace", "-"))[:20],
                "note": str(body.get("note", ""))[:300],
                "source": str(body.get("source", "strava"))[:30],
                "is_pr": bool(body.get("is_pr", False)),
                "hr_avg": int(body["hr_avg"]) if body.get("hr_avg") is not None else None,
                "hr_max": int(body["hr_max"]) if body.get("hr_max") is not None else None,
                "kcal": int(body["kcal"]) if body.get("kcal") is not None else None,
                "screenshot": body.get("screenshot"),
            }
            st.setdefault(dt, {}).setdefault("runs", []).append(entry)
            st[dt]["raga"] = True
            save_state(st)
            return self._json({"ok": True, "date": dt, "run": entry})

        if p == "/api/biometrics":
            day = st.setdefault(dt, {})
            bio = day.setdefault("biometrics", {})
            bio["source"] = str(body.get("source") or bio.get("source") or "health_connect")[:40]
            for k in ("steps", "active_kcal", "resting_hr", "hr_avg", "hr_max", "hrv_ms", "spo2_avg", "stress_avg", "stress_max"):
                if body.get(k) is not None:
                    try:
                        bio[k] = round(float(body[k]), 1) if k in ("hrv_ms", "spo2_avg") else int(round(float(body[k])))
                    except (TypeError, ValueError):
                        return self._json({"error": f"numeric {k} required"}, 400)
            if body.get("distance_km") is not None:
                try:
                    bio["distance_km"] = round(float(body["distance_km"]), 2)
                except (TypeError, ValueError):
                    return self._json({"error": "numeric distance_km required"}, 400)
            if isinstance(body.get("sleep"), dict):
                sl = bio.setdefault("sleep", {})
                in_sleep = body["sleep"]
                prev_dur = sl.get("duration_min") if isinstance(sl.get("duration_min"), (int, float)) else 0
                in_dur = in_sleep.get("duration_min")
                try:
                    in_dur_i = int(round(float(in_dur))) if in_dur is not None else None
                except (TypeError, ValueError):
                    return self._json({"error": "numeric sleep.duration_min required"}, 400)
                is_nap_only = (in_dur_i is not None and in_dur_i < 90 and prev_dur >= 90)
                if is_nap_only:
                    # Keep longer main sleep intact and record shorter incoming session as nap
                    sl["nap_min"] = max(int(sl.get("nap_min") or 0), in_dur_i)
                else:
                    if in_dur_i is not None:
                        sl["duration_min"] = in_dur_i
                    for k in ("deep_min", "light_min", "rem_min", "awake_min"):
                        if in_sleep.get(k) is not None:
                            try:
                                sl[k] = int(round(float(in_sleep[k])))
                            except (TypeError, ValueError):
                                return self._json({"error": f"numeric sleep.{k} required"}, 400)
                    for k in ("bedtime", "wake_time"):
                        if in_sleep.get(k):
                            sl[k] = str(in_sleep[k])[:10]
                if in_sleep.get("nap_min") is not None:
                    try:
                        sl["nap_min"] = int(round(float(in_sleep["nap_min"])))
                    except (TypeError, ValueError):
                        return self._json({"error": "numeric sleep.nap_min required"}, 400)
                if isinstance(sl.get("duration_min"), int) and sl["duration_min"] >= 360:
                    day["tidur"] = True
            bio["updated_at"] = datetime.now().isoformat(timespec="seconds")
            save_state(st)
            return self._json({"ok": True, "date": dt, "biometrics": bio})

        if p == "/api/analysis":
            insights = body.get("insights")
            if not isinstance(insights, list):
                return self._json({"error": "insights array required"}, 400)
            st.setdefault("_meta", {})["ai_analysis"] = {
                "source": str(body.get("source", "Hermes AI"))[:50],
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "insights": insights[:10],
            }
            save_state(st)
            return self._json({"ok": True, "ai_analysis": st["_meta"]["ai_analysis"]})

        return self._json({"error": "no route"}, 404)

    def do_PUT(self):
        if not self._check_auth():
            return
        u = urlparse(self.path)
        if u.path != "/api/evidence":
            return self._json({"error": "no route"}, 404)
        qs = parse_qs(u.query)
        raw_name = qs.get("name", [""])[0]
        cat = re.sub(r"[^a-z0-9]", "", qs.get("category", [""])[0].lower())
        dt = qs.get("date", [today().isoformat()])[0][:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
            dt = today().isoformat()

        name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name) or "img.jpg"
        if not re.search(r"\.(jpe?g|png|webp|gif|heic)$", name, re.I):
            name += ".jpg"
        if cat and cat not in name.lower():
            name = f"{cat}_{name}"
        if not re.match(r"^\d{4}-\d{2}-\d{2}_", name):
            name = f"{dt}_{name}"

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_UPLOAD:
            return self._json({"error": f"size 1B..{MAX_UPLOAD}"}, 413)
        os.makedirs(EVID, exist_ok=True)
        with open(os.path.join(EVID, name), "wb") as f:
            f.write(self.rfile.read(n))
        return self._json({"ok": True, "name": name, "url": "/evidence/" + name, "category": classify_evidence(name)})


if __name__ == "__main__":
    os.makedirs(EVID, exist_ok=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
