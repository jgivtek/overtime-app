import unittest
from datetime import date, datetime, timedelta

from coverage_workflow import (
    electrician_rest_violation,
    eligible_for_slot,
    intervals_overlap,
    rank_candidates,
    scheduled_shift,
    shift_interval,
)


class CoverageScheduleTests(unittest.TestCase):
    def test_overnight_shift_ends_on_following_date(self):
        start, end = shift_interval(date(2026, 11, 1), "10-6AM")
        self.assertEqual(start, datetime(2026, 11, 1, 22))
        self.assertEqual(end, datetime(2026, 11, 2, 6))

    def test_adjacent_shifts_do_not_overlap(self):
        day_shift = shift_interval(date(2026, 11, 2), "6-2PM")
        evening_shift = shift_interval(date(2026, 11, 2), "2-10PM")
        self.assertFalse(intervals_overlap(day_shift, evening_shift))

    def test_overnight_shift_overlaps_next_morning(self):
        overnight = shift_interval(date(2026, 11, 1), "10-6AM")
        morning = shift_interval(date(2026, 11, 2), "6-2PM")
        self.assertFalse(intervals_overlap(overnight, morning))

    def test_split_shift_override_and_day_off(self):
        self.assertEqual(
            scheduled_shift(
                date(2026, 11, 2),
                "SMV-00-SS",
                "6-2PM",
                {"Monday": "2-10PM"},
            ),
            "2-10PM",
        )
        self.assertIsNone(
            scheduled_shift(
                date(2026, 11, 1),
                "SMV-00-SS",
                "6-2PM",
                {"Sunday": "2-10PM"},
            )
        )

    def test_eligibility_requires_matching_craft_and_availability(self):
        allowed, reason = eligible_for_slot(
            work_date=date(2026, 11, 2),
            slot_shift="2-10PM",
            candidate_craft="Electrician",
            slot_craft="Electrician",
            job_symbol="GMV-00-SS",
            base_shift="6-2PM",
            available_by_preference=True,
        )
        self.assertTrue(allowed)
        self.assertIsNone(reason)

        allowed, reason = eligible_for_slot(
            work_date=date(2026, 11, 2),
            slot_shift="2-10PM",
            candidate_craft="Machinist",
            slot_craft="Electrician",
            job_symbol="EMV-00-SS",
            base_shift="6-2PM",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "Different craft")

    def test_eligibility_rejects_regular_shift_overlap(self):
        allowed, reason = eligible_for_slot(
            work_date=date(2026, 11, 2),
            slot_shift="6-2PM",
            candidate_craft="Electrician",
            slot_craft="Electrician",
            job_symbol="GMV-00-SS",
            base_shift="6-2PM",
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "Overlaps regular shift")

    def test_eligibility_rejects_missing_availability_and_absence(self):
        arguments = {
            "work_date": date(2026, 11, 2),
            "slot_shift": "2-10PM",
            "candidate_craft": "Electrician",
            "slot_craft": "Electrician",
            "job_symbol": "GMV-00-SS",
            "base_shift": "6-2PM",
        }
        self.assertEqual(
            eligible_for_slot(**arguments, available_by_preference=False),
            (False, "Not marked available for this shift"),
        )
        self.assertEqual(
            eligible_for_slot(**arguments, approved_absence=True),
            (False, "Approved absence"),
        )

    def test_candidates_rank_by_hours_then_numeric_seniority(self):
        candidates = [
            {"employee_number": "200002", "hours": 0},
            {"employee_number": "200010", "hours": 4},
            {"employee_number": "200001", "hours": 0},
        ]
        ranked = rank_candidates(candidates)
        self.assertEqual(
            [candidate["employee_number"] for candidate in ranked],
            ["200001", "200002", "200010"],
        )

    def test_electrician_can_work_twelve_adjacent_hours(self):
        regular = (datetime(2026, 11, 2, 6), datetime(2026, 11, 2, 14))
        overtime = (datetime(2026, 11, 2, 14), datetime(2026, 11, 2, 18))
        self.assertFalse(electrician_rest_violation(overtime, (regular,)))

    def test_electrician_needs_ten_hours_after_twelve_worked_hours(self):
        regular = (datetime(2026, 11, 2, 6), datetime(2026, 11, 2, 14))
        overtime = (datetime(2026, 11, 2, 14), datetime(2026, 11, 2, 18))
        next_shift_start = overtime[1] + timedelta(hours=9)
        next_shift = (next_shift_start, next_shift_start + timedelta(hours=8))
        self.assertTrue(
            electrician_rest_violation(next_shift, (regular, overtime))
        )

    def test_electrician_can_resume_after_ten_hours_rest(self):
        regular = (datetime(2026, 11, 2, 6), datetime(2026, 11, 2, 14))
        overtime = (datetime(2026, 11, 2, 14), datetime(2026, 11, 2, 18))
        next_shift_start = overtime[1] + timedelta(hours=10)
        next_shift = (next_shift_start, next_shift_start + timedelta(hours=8))
        self.assertFalse(
            electrician_rest_violation(next_shift, (regular, overtime))
        )

    def test_electrician_cannot_exceed_twelve_hours_without_full_rest(self):
        first = (datetime(2026, 11, 2, 6), datetime(2026, 11, 2, 14))
        second = (datetime(2026, 11, 2, 14), datetime(2026, 11, 2, 19))
        self.assertTrue(electrician_rest_violation(second, (first,)))


if __name__ == "__main__":
    unittest.main()
