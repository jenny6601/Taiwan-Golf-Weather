"""Build a public, key-free forecast cache for the V32.2 preview page.

Runs in GitHub Actions. Fetches six independent Open-Meteo models for each
of the 57 courses and writes data/forecast_cache.json. No secrets are required.
"""
from __future__ import annotations
import concurrent.futures
import datetime as dt
import json
import re
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "v32.2-preview.html"
OUTPUT = ROOT / "data" / "forecast_cache.json"
MODELS = [
    ("ECMWF IFS", "ecmwf_ifs025"),
    ("NOAA GFS", "ncep_gfs_seamless"),
    ("DWD ICON", "icon_seamless"),
    ("JMA GSM", "jma_seamless"),
    ("Canada GEM", "cmc_gem_seamless"),
    ("ECMWF AIFS", "ecmwf_aifs025_single"),
]
AIFS_MODEL_ID = "ecmwf_aifs025_single"
AIFS_REFRESH_HOURS = 5.5
AIFS_HOURLY = ",".join([
    "temperature_2m", "relative_humidity_2m", "apparent_temperature",
    "precipitation", "weather_code", "wind_speed_10m",
    "wind_direction_10m", "cloud_cover",
])
HOURLY = ",".join([
    "temperature_2m", "relative_humidity_2m", "apparent_temperature",
    "precipitation", "precipitation_probability", "weather_code",
    "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m",
    "cloud_cover", "uv_index",
])
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Taiwan-Golf-Weather-V32.2/1.0"})

# Open-Meteo public endpoints return HTTP 429 when hundreds of requests are
# launched in a burst. Serialize request starts and honor Retry-After.
REQUEST_INTERVAL_SECONDS = 0.8
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0

def wait_for_request_slot():
    global _LAST_REQUEST_AT
    with _REQUEST_LOCK:
        now = time.monotonic()
        delay = REQUEST_INTERVAL_SECONDS - (now - _LAST_REQUEST_AT)
        if delay > 0:
            time.sleep(delay)
        _LAST_REQUEST_AT = time.monotonic()


CORE_VALID_FIELDS = ("temp", "feel", "mm", "wind", "dir", "rh", "code")


def valid_day_rows(rows):
    return [
        row for row in rows
        if isinstance(row, dict)
        and all(row.get(field) is not None for field in CORE_VALID_FIELDS)
    ]


def choose_model_generated_at(previous_stamp, candidate_stamp, successful_courses, expected_courses):
    """Advance model freshness only after a complete successful course refresh."""
    if expected_courses > 0 and successful_courses == expected_courses:
        return candidate_stamp
    return previous_stamp


def count_fully_covered_courses(courses, forecast_date, model_label):
    """Count courses with at least nine complete daytime rows for one model."""
    return sum(
        len(valid_day_rows(
            entry.get("dates", {}).get(forecast_date, {})
            .get("modelRows", {}).get(model_label, [])
        )) >= 9
        for entry in courses.values()
    )


def validate_core_model_coverage(courses, forecast_date):
    if len(courses) != 57:
        raise RuntimeError(f"Cache has only {len(courses)}/57 courses; refusing to publish")
    insufficient = []
    coverage = {}
    for name, entry in courses.items():
        rows_by_model = entry.get("dates", {}).get(forecast_date, {}).get("modelRows", {})
        available = [
            label for label, _ in MODELS
            if len(valid_day_rows(rows_by_model.get(label, []))) >= 9
        ]
        coverage[name] = available
        if len(available) < 5:
            insufficient.append(f"{name}={len(available)}/6")
    if insufficient:
        raise RuntimeError(
            "Refusing to publish incomplete forecast cache: fewer than 5/6 core "
            "models with at least 9 daytime hours for "
            + ", ".join(insufficient[:12])
            + (f"; and {len(insufficient)-12} more courses" if len(insufficient) > 12 else "")
        )
    return coverage


def courses_from_html():
    source = HTML.read_text(encoding="utf-8")
    match = re.search(r"const taiwanCourses\s*=\s*(\[.*?\]);", source, re.S)
    if not match:
        raise RuntimeError("Cannot locate taiwanCourses array in v32.2-preview.html")
    courses = json.loads(match.group(1))
    if len(courses) != 57:
        raise RuntimeError(f"Expected 57 courses, found {len(courses)}")
    return courses


BATCH_SIZE = 19


def normalize_multi_location_payload(payload, expected_count):
    """Normalize Open-Meteo's multi-coordinate response to an ordered list."""
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or len(payload) != expected_count:
        actual = len(payload) if isinstance(payload, list) else type(payload).__name__
        raise RuntimeError(
            f"Multi-location response mismatch: expected {expected_count}, got {actual}"
        )
    return payload


def rows_by_date_from_hourly(hourly):
    times = hourly.get("time")
    if not isinstance(times, list) or not times:
        raise RuntimeError("API response missing hourly.time")
    rows_by_date = {}
    for i, stamp in enumerate(times):
        date, clock = stamp[:10], stamp[11:16]
        hour = int(clock[:2])
        if not 6 <= hour <= 18:
            continue

        def val(key):
            values = hourly.get(key)
            return values[i] if isinstance(values, list) and i < len(values) else None

        row = {
            "time": clock, "available": True,
            "temp": val("temperature_2m"),
            "feel": val("apparent_temperature"),
            "rain": val("precipitation_probability"),
            "mm": val("precipitation"),
            "code": val("weather_code"),
            "wind": val("wind_speed_10m"),
            "gust": val("wind_gusts_10m"),
            "dir": val("wind_direction_10m"),
            "rh": val("relative_humidity_2m"),
            "cloud": val("cloud_cover"), "uv": val("uv_index"),
        }
        # Do not store artificial hourly rows when the selected model has no
        # actual data at this forecast lead. Partial rows remain available
        # for field-level fusion, but do not satisfy the core coverage gate.
        if not any(row.get(field) is not None for field in CORE_VALID_FIELDS):
            continue
        rows_by_date.setdefault(date, []).append(row)
    return rows_by_date


def fetch_model_batch(courses, label, model):
    """Fetch one model for a small batch of courses using multi-coordinate API."""
    is_aifs = model == AIFS_MODEL_ID
    base_params = {
        "models": model, "timezone": "Asia/Taipei",
        "forecast_days": 15 if is_aifs else 16, "wind_speed_unit": "kmh",
    }
    if is_aifs:
        hourly_options = [AIFS_HOURLY]
    else:
        hourly_options = [
            HOURLY,
            HOURLY.replace(",uv_index", ""),
            "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,wind_gusts_10m,wind_direction_10m,cloud_cover",
            "temperature_2m,precipitation,weather_code,wind_speed_10m,wind_gusts_10m,wind_direction_10m",
        ]

    results = {}
    for offset in range(0, len(courses), BATCH_SIZE):
        chunk = courses[offset:offset + BATCH_SIZE]
        latitudes = ",".join(f"{float(course['lat']):.5f}" for course in chunk)
        longitudes = ",".join(f"{float(course['lon']):.5f}" for course in chunk)
        last = None
        chunk_succeeded = False

        for hourly_fields in hourly_options:
            for attempt in range(3):
                try:
                    params = {
                        **base_params,
                        "latitude": latitudes,
                        "longitude": longitudes,
                        "hourly": hourly_fields,
                    }
                    wait_for_request_slot()
                    response = SESSION.get(
                        "https://api.open-meteo.com/v1/forecast",
                        params=params, timeout=45,
                    )
                    if response.status_code == 429:
                        retry_after = response.headers.get("Retry-After", "")
                        try:
                            delay = float(retry_after)
                        except (TypeError, ValueError):
                            delay = min(60.0, 10.0 * (2 ** attempt))
                        last = RuntimeError(
                            f"HTTP 429 rate limit; retrying after {delay:.1f}s"
                        )
                        if attempt < 2:
                            time.sleep(max(1.0, min(delay, 60.0)))
                            continue
                        response.raise_for_status()
                    response.raise_for_status()
                    payload = normalize_multi_location_payload(
                        response.json(), len(chunk)
                    )

                    for course, location_data in zip(chunk, payload):
                        name = course["name"]
                        try:
                            if location_data.get("error"):
                                raise RuntimeError(
                                    location_data.get("reason", "location response error")
                                )
                            hourly = location_data.get("hourly") or {}
                            results[name] = (label, rows_by_date_from_hourly(hourly))
                        except Exception as exc:
                            results[name] = RuntimeError(f"{label}: {exc}")

                    chunk_succeeded = True
                    break
                except Exception as exc:
                    last = exc
                    if attempt < 2:
                        time.sleep(1 + attempt)
            if chunk_succeeded:
                break

        if not chunk_succeeded:
            for course in chunk:
                results[course["name"]] = RuntimeError(f"{label}: {last}")

    return results

def main():
    courses = courses_from_html()
    now = dt.datetime.now(dt.timezone.utc)
    now_iso = now.isoformat()
    today = now.astimezone(dt.timezone(dt.timedelta(hours=8))).date()

    # AIFS is published every six hours. Reuse the last successful AIFS rows
    # between model cycles instead of making 57 redundant requests every hour.
    previous = {}
    if OUTPUT.exists():
        try:
            previous = json.loads(OUTPUT.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"Previous forecast cache could not be reused: {exc}")
    previous_model_times = previous.get("model_generated_at", {}) if isinstance(previous, dict) else {}
    previous_aifs_time = previous_model_times.get("ECMWF AIFS")
    try:
        previous_aifs_dt = dt.datetime.fromisoformat(previous_aifs_time.replace("Z", "+00:00"))
        if previous_aifs_dt.tzinfo is None:
            previous_aifs_dt = previous_aifs_dt.replace(tzinfo=dt.timezone.utc)
    except Exception:
        previous_aifs_dt = None
    refresh_aifs = previous_aifs_dt is None or (now - previous_aifs_dt).total_seconds() >= AIFS_REFRESH_HOURS * 3600

    cache = {
        "schema_version": 1,
        "generated_at": now_iso,
        "timezone": "Asia/Taipei",
        "course_count": len(courses),
        "model_names": [x[0] for x in MODELS],
        "model_metadata": {
            "ECMWF AIFS": {
                "model_id": AIFS_MODEL_ID,
                "native_temporal_resolution": "6-hourly",
                "display_temporal_resolution": "hourly-interpolated-by-Open-Meteo",
                "forecast_horizon_days": 15,
                "limitations": ["no_native_precipitation_probability", "no_native_wind_gusts", "no_uv_index"],
            }
        },
        # Preserve only timestamps from the last successful full-course
        # refresh. Never stamp a model as fresh before its API fetch succeeds.
        "model_generated_at": {
            label: stamp for label, stamp in previous_model_times.items()
            if label in {name for name, _ in MODELS}
        },
        "courses": {},
        "errors": [],
    }
    if previous_aifs_time:
        cache["model_generated_at"]["ECMWF AIFS"] = previous_aifs_time

    # Preserve the last successful AIFS rows when the six-hour cycle is not due,
    # or when a single course temporarily fails during a refresh.
    for name, old_entry in (previous.get("courses", {}) if isinstance(previous, dict) else {}).items():
        if name not in {c["name"] for c in courses}:
            continue
        entry = cache["courses"].setdefault(name, {
            "lat": old_entry.get("lat"), "lon": old_entry.get("lon"), "dates": {}
        })
        for date, old_day in old_entry.get("dates", {}).items():
            old_rows = old_day.get("modelRows", {}).get("ECMWF AIFS")
            if old_rows:
                entry["dates"].setdefault(date, {"modelRows": {}, "forecastSource": "六模型獨立來源"})["modelRows"]["ECMWF AIFS"] = old_rows

    models_to_fetch = [x for x in MODELS if x[1] != AIFS_MODEL_ID or refresh_aifs]
    valid_courses = []
    for course in courses:
        try:
            lat, lon = float(course["lat"]), float(course["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("invalid coordinates")
            valid_courses.append(course)
        except Exception as exc:
            cache["errors"].append(f'{course.get("name", "unknown")}: {exc}')

    # Multi-coordinate requests reduce 342 single-course calls to at most
    # 18 batched calls (57 courses in batches of 19, for six models).
    model_jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        for label, model in models_to_fetch:
            model_jobs.append((
                label, model,
                pool.submit(fetch_model_batch, valid_courses, label, model)
            ))

        aifs_success = 0
        for label, model, future in model_jobs:
            try:
                batch_results = future.result()
            except Exception as exc:
                batch_results = {
                    course["name"]: RuntimeError(f"{label}: {exc}")
                    for course in valid_courses
                }

            for course in valid_courses:
                name = course["name"]
                entry = cache["courses"].setdefault(name, {
                    "lat": course["lat"], "lon": course["lon"], "dates": {}
                })
                result = batch_results.get(name)
                if isinstance(result, Exception) or result is None:
                    cache["errors"].append(
                        f"{name} / {label}: {result or 'missing batch result'}"
                    )
                    continue

                result_label, date_rows = result
                if (
                    result_label == "ECMWF AIFS"
                    and len(valid_day_rows(date_rows.get(today_key, []))) >= 9
                ):
                    # Count only newly fetched valid AIFS rows; cached rows
                    # preserved from the previous cycle must not prove freshness.
                    aifs_success += 1
                for date, rows in date_rows.items():
                    entry["dates"].setdefault(
                        date, {"modelRows": {}, "forecastSource": "六模型獨立來源"}
                    )
                    entry["dates"][date]["modelRows"][result_label] = rows

    today_key = today.isoformat()

    # Update a model's generation timestamp only when all 57 courses have
    # at least nine complete daytime rows for today's forecast. A partial
    # refresh may update some course rows, but must not make the model-wide
    # freshness timestamp look newer than its weakest course.
    for label, _model in MODELS:
        if _model == AIFS_MODEL_ID:
            continue
        successful_courses = count_fully_covered_courses(
            cache["courses"], today_key, label
        )
        updated_stamp = choose_model_generated_at(
            cache["model_generated_at"].get(label), now_iso,
            successful_courses, len(courses)
        )
        if updated_stamp == now_iso:
            cache["model_generated_at"][label] = updated_stamp
        else:
            cache["errors"].append(
                f"{label} refresh incomplete: {successful_courses}/{len(courses)} courses; "
                "previous model timestamp retained"
            )

    if refresh_aifs:
        updated_stamp = choose_model_generated_at(
            cache["model_generated_at"].get("ECMWF AIFS"), now_iso,
            aifs_success, len(courses)
        )
        if updated_stamp == now_iso:
            cache["model_generated_at"]["ECMWF AIFS"] = updated_stamp
        else:
            cache["errors"].append(
                f"ECMWF AIFS refresh incomplete: {aifs_success}/{len(courses)} "
                "courses with nine complete daytime rows; previous model timestamp retained"
            )

    coverage = validate_core_model_coverage(cache["courses"], today_key)

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")),
                      encoding="utf-8")
    aifs_status = "refreshed" if refresh_aifs and aifs_success == len(courses) else "reused"
    print(f"Forecast cache written: {len(coverage)}/{len(courses)} courses; "
          f"minimum core-model coverage=5/6; AIFS={aifs_status} "
          f"({cache['model_generated_at'].get('ECMWF AIFS', 'not yet available')}); "
          f"{len(cache['errors'])} errors; generated_at={now_iso}")

if __name__ == "__main__":
    main()
