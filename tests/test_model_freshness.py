import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_forecast_cache as builder


def make_rows(count=13, complete=True):
    fields = {
        "temp": 22.0, "feel": 22.0, "mm": 0.0,
        "wind": 3.0, "dir": 180.0, "rh": 60.0, "code": 1,
    }
    if not complete:
        fields["temp"] = None
    return [
        {"time": f"{hour:02d}:00", **fields}
        for hour in range(6, 6 + count)
    ]


def make_courses(count=57, row_count=13, complete=True):
    return {
        f"course-{i:02d}": {
            "dates": {
                "2026-12-15": {
                    "modelRows": {"ECMWF IFS": make_rows(row_count, complete)}
                }
            }
        }
        for i in range(count)
    }


class ModelFreshnessCoverageTests(unittest.TestCase):
    def test_timestamp_advances_only_after_all_courses_succeed(self):
        self.assertEqual(
            builder.choose_model_generated_at(
                "2026-12-15T01:00:00+00:00",
                "2026-12-15T04:00:00+00:00",
                57, 57,
            ),
            "2026-12-15T04:00:00+00:00",
        )

    def test_partial_refresh_preserves_previous_timestamp(self):
        previous = "2026-12-15T01:00:00+00:00"
        self.assertEqual(
            builder.choose_model_generated_at(
                previous, "2026-12-15T04:00:00+00:00", 56, 57
            ),
            previous,
        )

    def test_zero_course_refresh_does_not_create_fresh_timestamp(self):
        self.assertIsNone(
            builder.choose_model_generated_at(None, "2026-12-15T04:00:00+00:00", 0, 57)
        )

    def test_all_57_courses_with_nine_complete_hours_are_covered(self):
        courses = make_courses(row_count=9)
        self.assertEqual(
            builder.count_fully_covered_courses(courses, "2026-12-15", "ECMWF IFS"),
            57,
        )

    def test_a_partial_course_failure_prevents_model_wide_freshness(self):
        courses = make_courses()
        courses["course-56"]["dates"]["2026-12-15"]["modelRows"]["ECMWF IFS"] = []
        self.assertEqual(
            builder.count_fully_covered_courses(courses, "2026-12-15", "ECMWF IFS"),
            56,
        )

    def test_fewer_than_nine_hours_do_not_count_as_fresh(self):
        courses = make_courses(row_count=8)
        self.assertEqual(
            builder.count_fully_covered_courses(courses, "2026-12-15", "ECMWF IFS"),
            0,
        )

    def test_rows_with_missing_core_values_do_not_count_as_fresh(self):
        courses = make_courses(complete=False)
        self.assertEqual(
            builder.count_fully_covered_courses(courses, "2026-12-15", "ECMWF IFS"),
            0,
        )

    def test_aifs_refresh_uses_same_full_course_coverage_rule(self):
        courses = make_courses()
        for entry in courses.values():
            entry["dates"]["2026-12-15"]["modelRows"]["ECMWF AIFS"] = make_rows()
        self.assertEqual(
            builder.count_fully_covered_courses(courses, "2026-12-15", "ECMWF AIFS"),
            57,
        )


if __name__ == "__main__":
    unittest.main()
