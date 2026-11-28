#!/usr/bin/env python3
"""Detailed read-only quality audit for the 57-course six-model forecast cache."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CACHE_PATH = ROOT / "data" / "forecast_cache.json"
TZ = ZoneInfo("Asia/Taipei")
CORE_MODELS = (
    "ECMWF IFS", "NOAA GFS", "DWD ICON",
    "JMA GSM", "Canada GEM", "ECMWF AIFS",
)
OPTIONAL_FIELDS = {
    "ECMWF IFS": set(),
    "NOAA GFS": set(),
    "DWD ICON": set(),
    "JMA GSM": {"rain", "gust"},
    "Canada GEM": set(),
    "ECMWF AIFS": {"rain", "gust"},
}
CORE_ROW_FIELDS = ("temp", "feel", "mm", "wind", "dir", "rh", "code")
MIN_DAY_ROWS = 9


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp has no timezone: {value}")
    return parsed.astimezone(timezone.utc)


def valid_rows(rows: list[dict]) -> list[dict]:
    return [
        row for row in rows
        if isinstance(row, dict)
        and all(row.get(field) is not None for field in CORE_ROW_FIELDS)
    ]


def audit_cache(cache: dict) -> dict:
    courses = cache.get("courses")
    model_names = cache.get("model_names") or []
    if not isinstance(courses, dict) or len(courses) != 57:
        raise RuntimeError(f"Expected exactly 57 courses; found {len(courses or {})}")
    missing_models = [model for model in CORE_MODELS if model not in model_names]
    if missing_models:
        raise RuntimeError("Missing core models: " + ", ".join(missing_models))

    generated = parse_timestamp(cache.get("generated_at"))
    forecast_date = generated.astimezone(TZ).date().isoformat()
    model_generated_at = cache.get("model_generated_at") or {}
    model_age_hours = {}
    now = datetime.now(timezone.utc)
    for model in CORE_MODELS:
        stamp = model_generated_at.get(model)
        if not stamp:
            raise RuntimeError(f"Missing model_generated_at for {model}")
        age = (now - parse_timestamp(stamp)).total_seconds() / 3600
        if age < -0.083:
            raise RuntimeError(f"{model} has a future-dated generation timestamp")
        model_age_hours[model] = round(age, 2)

    today_counts = Counter()
    optional_gaps = Counter()
    identical_pairs = Counter()
    gust_below_wind = 0
    future_dates = sorted({
        date
        for entry in courses.values()
        for date in (entry.get("dates") or {})
        if date >= forecast_date
    })
    if not future_dates:
        raise RuntimeError("No current or future forecast dates in cache")

    date_coverage = {}
    low_confidence_dates = []
    for date in future_dates:
        course_min = 6
        model_counts = Counter()
        course_under_gate = []
        for course_name, entry in courses.items():
            rows_by_model = (
                (entry.get("dates") or {}).get(date, {}).get("modelRows") or {}
            )
            available = []
            fingerprints = {}
            for model in CORE_MODELS:
                raw_rows = rows_by_model.get(model) or []
                rows = valid_rows(raw_rows)
                if len(rows) >= MIN_DAY_ROWS:
                    available.append(model)
                    model_counts[model] += 1
                    if date == forecast_date:
                        today_counts[model] += 1
                    for row in rows:
                        for field in ("rain", "gust"):
                            if field not in OPTIONAL_FIELDS[model] and row.get(field) is None:
                                optional_gaps[(model, field)] += 1
                        wind, gust = row.get("wind"), row.get("gust")
                        if wind is not None and gust is not None and float(gust) < float(wind):
                            gust_below_wind += 1
                    fingerprints[model] = tuple(
                        (row.get("temp"), row.get("mm"), row.get("wind"))
                        for row in rows
                    )
            course_min = min(course_min, len(available))
            if date == forecast_date and len(available) < 5:
                course_under_gate.append(f"{course_name}={len(available)}/6")
            if date == forecast_date:
                for i, first in enumerate(CORE_MODELS):
                    if first not in fingerprints:
                        continue
                    for second in CORE_MODELS[i + 1:]:
                        if second in fingerprints and fingerprints[first] == fingerprints[second]:
                            identical_pairs[(first, second)] += 1
        if course_under_gate:
            raise RuntimeError(
                f"{date}: {len(course_under_gate)} courses below today's 5/6 gate: "
                + ", ".join(course_under_gate[:8])
            )
        if course_min < 3:
            low_confidence_dates.append(date)
        date_coverage[date] = {
            "minimum_models_per_course": course_min,
            "models_covering_57_courses": {
                model: model_counts[model] for model in CORE_MODELS
            },
        }

    return {
        "generated_at": cache.get("generated_at"),
        "forecast_date": forecast_date,
        "course_count": len(courses),
        "model_names": model_names,
        "today_model_coverage": {
            model: today_counts[model] for model in CORE_MODELS
        },
        "future_date_span": [future_dates[0], future_dates[-1]],
        "future_date_count": len(future_dates),
        "date_coverage": date_coverage,
        "low_confidence_dates_below_3_models": low_confidence_dates,
        "model_age_hours": model_age_hours,
        "non_optional_rain_or_gust_gaps": {
            f"{model}:{field}": count
            for (model, field), count in optional_gaps.items()
        },
        "identical_model_profiles_today": {
            f"{first} == {second}": count
            for (first, second), count in identical_pairs.items()
        },
        "gust_below_instant_wind_rows_nonblocking": gust_below_wind,
        "recorded_errors": len(cache.get("errors") or []),
    }


def main() -> None:
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    report = audit_cache(cache)
    print("DETAILED FORECAST CACHE AUDIT: PASS")
    print(f"Generated: {report['generated_at']}")
    print(f"Taipei forecast date: {report['forecast_date']}")
    print(f"Courses: {report['course_count']}/57")
    print("Today's valid model coverage: " + ", ".join(
        f"{model} {count}/57"
        for model, count in report["today_model_coverage"].items()
    ))
    print(
        f"Future forecast dates: {report['future_date_span'][0]} to "
        f"{report['future_date_span'][1]} ({report['future_date_count']} dates)"
    )
    for date, coverage in report["date_coverage"].items():
        model_min = coverage["minimum_models_per_course"]
        print(f"- {date}: minimum {model_min}/6 valid models per course")
    print("Model data ages (hours): " + json.dumps(report["model_age_hours"]))
    print("Non-optional rain/gust gaps: " + json.dumps(
        report["non_optional_rain_or_gust_gaps"], ensure_ascii=False
    ))
    print("Identical model profiles today: " + json.dumps(
        report["identical_model_profiles_today"], ensure_ascii=False
    ))
    print(
        "Gust below instantaneous wind rows (non-blocking timing diagnostic): "
        f"{report['gust_below_instant_wind_rows_nonblocking']}"
    )
    if report["low_confidence_dates_below_3_models"]:
        print(
            "LOW-CONFIDENCE HORIZON WARNING (<3 valid core models): "
            + ", ".join(report["low_confidence_dates_below_3_models"])
        )
    print(f"Recorded API errors: {report['recorded_errors']}")


if __name__ == "__main__":
    main()
