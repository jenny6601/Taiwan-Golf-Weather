import inspect
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_forecast_cache as builder


class CoreModelCoverageTests(unittest.TestCase):
    def make_courses(self, available_models, row_count=13, count=57):
        rows = {
            name: [{
                "time": f"{hour:02d}:00", "temp": 22.0, "feel": 22.0,
                "mm": 0.0, "wind": 3.0, "dir": 180.0,
                "rh": 60.0, "code": 1,
            } for hour in range(6, 6 + row_count)]
            for name in available_models
        }
        return {
            f"course-{i:02d}": {
                "dates": {"2026-11-29": {"modelRows": rows}}
            }
            for i in range(count)
        }

    def test_hourly_parser_drops_all_null_model_horizon_rows(self):
        hourly = {
            "time": ["2026-11-29T06:00"],
            "temperature_2m": [None], "apparent_temperature": [None],
            "precipitation": [None], "precipitation_probability": [None],
            "weather_code": [None], "wind_speed_10m": [None],
            "wind_gusts_10m": [None], "wind_direction_10m": [None],
            "relative_humidity_2m": [None], "cloud_cover": [None], "uv_index": [None],
        }
        self.assertEqual(builder.rows_by_date_from_hourly(hourly), {})

    def test_normalizes_multi_location_payload(self):
        one = {"hourly": {"time": ["2026-11-29T06:00"]}}
        self.assertEqual(builder.normalize_multi_location_payload(one, 1), [one])
        two = [one, one]
        self.assertEqual(builder.normalize_multi_location_payload(two, 2), two)

    def test_rejects_incomplete_multi_location_payload(self):
        with self.assertRaisesRegex(RuntimeError, "expected 2, got 1"):
            builder.normalize_multi_location_payload([{"hourly": {}}], 2)

    def test_builder_completion_summary_uses_defined_timestamp(self):
        source = inspect.getsource(builder.main)
        self.assertIn("generated_at={now_iso}", source)
        self.assertNotIn("generated_at={generated_at}", source)

    def test_rejects_aifs_only_cache(self):
        courses = self.make_courses(["ECMWF AIFS"])
        with self.assertRaisesRegex(RuntimeError, "fewer than 5/6"):
            builder.validate_core_model_coverage(courses, "2026-11-29")

    def test_accepts_five_of_six_models_for_all_courses(self):
        courses = self.make_courses([
            "ECMWF IFS", "NOAA GFS", "DWD ICON", "JMA GSM", "Canada GEM"
        ])
        coverage = builder.validate_core_model_coverage(courses, "2026-11-29")
        self.assertEqual(len(coverage), 57)
        self.assertTrue(all(len(models) == 5 for models in coverage.values()))

    def test_rejects_a_model_with_fewer_than_nine_daytime_rows(self):
        courses = self.make_courses([
            "ECMWF IFS", "NOAA GFS", "DWD ICON", "JMA GSM"
        ])
        for entry in courses.values():
            entry["dates"]["2026-11-29"]["modelRows"]["Canada GEM"] = [
                {"time": f"{hour:02d}:00"} for hour in range(6, 14)
            ]
        with self.assertRaisesRegex(RuntimeError, "fewer than 5/6"):
            builder.validate_core_model_coverage(courses, "2026-11-29")

    def test_rejects_nine_rows_with_empty_core_values(self):
        courses = self.make_courses([
            "ECMWF IFS", "NOAA GFS", "DWD ICON", "JMA GSM", "Canada GEM"
        ])
        for entry in courses.values():
            rows = entry["dates"]["2026-11-29"]["modelRows"]["Canada GEM"]
            for row in rows:
                row["temp"] = None
        with self.assertRaisesRegex(RuntimeError, "fewer than 5/6"):
            builder.validate_core_model_coverage(courses, "2026-11-29")

    def test_rejects_missing_course(self):
        courses = self.make_courses([
            "ECMWF IFS", "NOAA GFS", "DWD ICON", "JMA GSM", "Canada GEM"
        ], count=56)
        with self.assertRaisesRegex(RuntimeError, "56/57"):
            builder.validate_core_model_coverage(courses, "2026-11-29")


if __name__ == "__main__":
    unittest.main()
