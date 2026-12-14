#!/usr/bin/env python3
"""Parse Android Health Connect Scheduled Export (.zip or .db) -> GlowUp 90 API.

Zero external dependencies (Python 3.11+ stdlib only).

Usage:
  python3 parse_health_connect.py export.zip --dry-run
  python3 parse_health_connect.py export.zip --push https://glowup.alindra.my.id --api-key "$GLOWUP_API_KEY"
"""
import argparse
import json
import os
import sqlite3
import tempfile
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

WIB = timezone(timedelta(hours=7))


def _ts_date(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=WIB).date().isoformat()


def _ts_hm(ms: int | float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=WIB).strftime("%H:%M")


def _extract_db(path: str, tmpdir: str) -> str:
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path, "r") as zf:
            db_names = [n for n in zf.namelist() if n.endswith(".db") or "health_connect_export" in n]
            if not db_names:
                raise FileNotFoundError(f"Tidak ditemukan file .db di dalam {path}")
            return zf.extract(db_names[0], tmpdir)
    return path


def _table_cols(cur: sqlite3.Cursor, table: str) -> set[str]:
    try:
        return {r[1] for r in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def parse_export(db_path: str) -> tuple[dict[str, dict], list[dict]]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    days: dict[str, dict] = defaultdict(lambda: {"source": "health_connect"})
    runs: list[dict] = []

    # 1. Steps
    cols = _table_cols(cur, "steps_record_table")
    if {"start_time", "count"}.issubset(cols):
        for start_ms, count in cur.execute("SELECT start_time, count FROM steps_record_table"):
            dt = _ts_date(start_ms)
            if dt and count:
                days[dt]["steps"] = days[dt].get("steps", 0) + int(count)

    # 2. Distance (meters -> km)
    cols = _table_cols(cur, "distance_record_table")
    if {"start_time", "distance"}.issubset(cols):
        for start_ms, dist_m in cur.execute("SELECT start_time, distance FROM distance_record_table"):
            dt = _ts_date(start_ms)
            if dt and dist_m:
                days[dt]["distance_km"] = round(days[dt].get("distance_km", 0.0) + float(dist_m) / 1000.0, 2)

    # 3. Active calories (calories -> kcal if stored in cal, else kcal)
    cols = _table_cols(cur, "active_calories_burned_record_table")
    if {"start_time", "energy"}.issubset(cols):
        for start_ms, energy in cur.execute("SELECT start_time, energy FROM active_calories_burned_record_table"):
            dt = _ts_date(start_ms)
            if dt and energy:
                kcal = float(energy) / 1000.0 if float(energy) > 10000 else float(energy)
                days[dt]["active_kcal"] = round(days[dt].get("active_kcal", 0.0) + kcal)

    # 4. Heart rate series
    hr_by_day: dict[str, list[int]] = defaultdict(list)
    cols = _table_cols(cur, "heart_rate_record_series_table")
    hr_cols = _table_cols(cur, "heart_rate_record_table")
    if {"parent_key", "beats_per_minute", "epoch_millis"}.issubset(cols):
        for bpm, epoch_ms in cur.execute("SELECT beats_per_minute, epoch_millis FROM heart_rate_record_series_table"):
            dt = _ts_date(epoch_ms)
            if dt and bpm and 30 <= bpm <= 230:
                hr_by_day[dt].append(int(bpm))
    elif {"start_time", "beats_per_minute"}.issubset(hr_cols):
        for start_ms, bpm in cur.execute("SELECT start_time, beats_per_minute FROM heart_rate_record_table"):
            dt = _ts_date(start_ms)
            if dt and bpm and 30 <= bpm <= 230:
                hr_by_day[dt].append(int(bpm))

    for dt, vals in hr_by_day.items():
        days[dt]["hr_avg"] = round(sum(vals) / len(vals))
        days[dt]["hr_max"] = max(vals)
        vals_sorted = sorted(vals)
        p10 = vals_sorted[max(0, int(len(vals_sorted) * 0.1))]
        days[dt].setdefault("resting_hr", p10)

    # 5. HRV (RMSSD ms)
    hrv_by_day: dict[str, list[float]] = defaultdict(list)
    cols = _table_cols(cur, "heart_rate_variability_rmssd_record_table")
    if {"time", "heart_rate_variability_millis"}.issubset(cols):
        for t_ms, ms in cur.execute("SELECT time, heart_rate_variability_millis FROM heart_rate_variability_rmssd_record_table"):
            dt = _ts_date(t_ms)
            if dt and ms and 5 <= ms <= 250:
                hrv_by_day[dt].append(float(ms))
    for dt, vals in hrv_by_day.items():
        days[dt]["hrv_ms"] = round(sum(vals) / len(vals), 1)

    # 6. SpO2
    spo2_by_day: dict[str, list[float]] = defaultdict(list)
    cols = _table_cols(cur, "oxygen_saturation_record_table")
    if {"time", "percentage"}.issubset(cols):
        for t_ms, pct in cur.execute("SELECT time, percentage FROM oxygen_saturation_record_table"):
            dt = _ts_date(t_ms)
            if dt and pct and 70 <= pct <= 100:
                spo2_by_day[dt].append(float(pct))
    for dt, vals in spo2_by_day.items():
        days[dt]["spo2_avg"] = round(sum(vals) / len(vals), 1)

    # 7. Sleep sessions & stages (Health Connect stage types: 1=AWAKE, 4=LIGHT, 5=DEEP, 6=REM)
    cols = _table_cols(cur, "sleep_session_record_table")
    if {"start_time", "end_time"}.issubset(cols):
        stage_cols = _table_cols(cur, "sleep_stages_table")
        has_row_id = "row_id" in cols and {"parent_key", "stage_type", "stage_start_time", "stage_end_time"}.issubset(stage_cols)
        rows = cur.execute(
            f"SELECT {'row_id, ' if has_row_id else ''}start_time, end_time FROM sleep_session_record_table"
        ).fetchall()
        for row in rows:
            if has_row_id:
                row_id, start_ms, end_ms = row
            else:
                row_id, start_ms, end_ms = None, row[0], row[1]
            if not start_ms or not end_ms or end_ms <= start_ms:
                continue
            dt = _ts_date(end_ms)
            dur_min = round((end_ms - start_ms) / 60000.0)
            if not dt or dur_min < 20:
                continue
            sl = days[dt].setdefault("sleep", {"duration_min": 0, "deep_min": 0, "light_min": 0, "rem_min": 0, "awake_min": 0})
            if dur_min > sl["duration_min"]:
                sl["duration_min"] = dur_min
                sl["bedtime"] = _ts_hm(start_ms)
                sl["wake_time"] = _ts_hm(end_ms)
            if has_row_id and row_id is not None:
                for st_type, s_ms, e_ms in cur.execute(
                    "SELECT stage_type, stage_start_time, stage_end_time FROM sleep_stages_table WHERE parent_key = ?",
                    (row_id,),
                ):
                    dm = max(0, round((e_ms - s_ms) / 60000.0))
                    if st_type == 1:
                        sl["awake_min"] += dm
                    elif st_type == 4:
                        sl["light_min"] += dm
                    elif st_type == 5:
                        sl["deep_min"] += dm
                    elif st_type == 6:
                        sl["rem_min"] += dm

    # 8. Running exercise sessions (exercise_type 56 = RUNNING, 57 = RUNNING_TREADMILL)
    cols = _table_cols(cur, "exercise_session_record_table")
    if {"start_time", "end_time", "exercise_type"}.issubset(cols):
        for start_ms, end_ms, ex_type in cur.execute(
            "SELECT start_time, end_time, exercise_type FROM exercise_session_record_table WHERE exercise_type IN (56, 57)"
        ):
            dt = _ts_date(start_ms)
            if not dt or not end_ms or end_ms <= start_ms:
                continue
            dur_sec = int((end_ms - start_ms) / 1000)
            mm, ss = divmod(dur_sec, 60)
            hh, mm = divmod(mm, 60)
            dur_str = f"{hh}:{mm:02d}:{ss:02d}" if hh else f"{mm}:{ss:02d}"
            dist_km = days[dt].get("distance_km", 0.0)
            pace = "-"
            if dist_km > 0:
                p_sec = round(dur_sec / dist_km)
                pace = f"{p_sec // 60}:{p_sec % 60:02d}"
            runs.append({
                "date": dt,
                "distance_km": dist_km,
                "duration": dur_str,
                "pace": pace,
                "hr_avg": days[dt].get("hr_avg"),
                "hr_max": days[dt].get("hr_max"),
                "source": "health_connect",
                "note": "Synced from Health Connect",
            })

    conn.close()
    return dict(sorted(days.items())), runs


def post_json(base_url: str, path: str, payload: dict, api_key: str) -> dict:
    url = base_url.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description="Parse Health Connect export ZIP/DB -> GlowUp 90 API")
    ap.add_argument("export_path", help="Path ke file .zip atau .db hasil Scheduled Export Health Connect")
    ap.add_argument("--dry-run", action="store_true", help="Tampilkan JSON hasil parse tanpa mengirim")
    ap.add_argument("--push", metavar="BASE_URL", help="URL server GlowUp 90 (mis. https://glowup.alindra.my.id)")
    ap.add_argument("--api-key", default=os.environ.get("GLOWUP_API_KEY", ""), help="X-API-Key server")
    ap.add_argument("--days", type=int, default=7, help="Jumlah hari terakhir yang dikirim (default: 7)")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = _extract_db(args.export_path, tmpdir)
        days, runs = parse_export(db_path)

    recent_dates = sorted(days.keys())[-args.days:]
    out = {
        "biometrics": [{"date": dt, **days[dt]} for dt in recent_dates],
        "runs": [r for r in runs if r["date"] in recent_dates],
    }

    if args.dry_run or not args.push:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    for b in out["biometrics"]:
        res = post_json(args.push, "/api/biometrics", b, args.api_key)
        print(f"POST /api/biometrics {b['date']} -> ok={res.get('ok')}")
    for r in out["runs"]:
        res = post_json(args.push, "/api/run", r, args.api_key)
        print(f"POST /api/run {r['date']} -> ok={res.get('ok')}")


if __name__ == "__main__":
    main()
