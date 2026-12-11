import os
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from streamlit.testing.v1 import AppTest

from foreman_coverage import (
    confirm_coverage,
    confirmation_deadline,
    ensure_foreman_schema,
    overtime_totals,
    preferred_foremen,
    rank_foremen,
    report_time_off,
    save_availability,
    set_interest,
    refresh_confirmation_windows,
)
from foreman_portal import adjacent_month, calendar_day_status, coverage_day_counts, group_my_overtime


class CoverageCalendarTests(unittest.TestCase):
    def test_month_navigation_crosses_year_and_handles_leap_month(self):
        self.assertEqual(adjacent_month(date(2026, 12, 1), 1), date(2027, 1, 1))
        self.assertEqual(adjacent_month(date(2027, 1, 1), -1), date(2026, 12, 1))
        self.assertEqual(adjacent_month(date(2028, 3, 1), -1), date(2028, 2, 1))

    def test_open_takes_red_priority_over_covered_and_cancelled_jobs(self):
        self.assertEqual(calendar_day_status({"open": 1, "covered": 2, "cancelled": 1}), "open")
        self.assertEqual(calendar_day_status({"open": 0, "covered": 2, "cancelled": 1}), "covered")
        self.assertEqual(calendar_day_status({"open": 0, "covered": 0, "cancelled": 1}), "neutral")
        self.assertEqual(calendar_day_status({"open": 0, "covered": 0, "cancelled": 0}), "neutral")

    def test_counts_include_each_status_and_distinguish_months(self):
        jobs = [
            {"work_date": date(2026, 11, 16), "status": status}
            for status in ["blanked", "offered", "covered", "cancelled"]
        ] + [{"work_date": date(2026, 12, 16), "status": "covered"}]
        self.assertEqual(coverage_day_counts(jobs), {
            date(2026, 11, 16): {"open": 2, "covered": 1, "cancelled": 1},
            date(2026, 12, 16): {"open": 0, "covered": 1, "cancelled": 0},
        })

    def test_selecting_a_day_shows_each_covered_job_and_foreman(self):
        app = AppTest.from_string(
            "from datetime import date, datetime\n"
            "from zoneinfo import ZoneInfo\n"
            "from foreman_portal import render_job_filter\n"
            "jobs = [\n"
            "    {'id': 1, 'work_date': date(2026, 11, 16), 'status': 'covered', "
            "'job_symbol': 'JOB-A', 'extra_reason': None, 'shift': '6-2PM', 'covering_name': 'Alex'},\n"
            "    {'id': 2, 'work_date': date(2026, 11, 16), 'status': 'covered', "
            "'job_symbol': 'JOB-B', 'extra_reason': None, 'shift': '2-10PM', 'covering_name': None},\n"
            "    {'id': 3, 'work_date': date(2026, 11, 17), 'status': 'covered', "
            "'job_symbol': 'JOB-C', 'extra_reason': None, 'shift': '6-2PM', 'covering_name': 'Sam'},\n"
            "]\n"
            "render_job_filter(jobs, datetime(2026, 11, 15, 8, tzinfo=ZoneInfo('America/New_York')), "
            "ZoneInfo('America/New_York'))\n"
        ).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.success)
        app.button(key="foreman_calendar_2026-11-16").click().run()
        self.assertFalse(app.exception)
        self.assertEqual([item.value for item in app.success], [
            "Job #1 · JOB-A · 6 AM–2 PM — Covered by Alex",
            "Job #2 · JOB-B · 2 PM–10 PM — Covering foreman not recorded",
        ])
        app.get("segmented_control")[0].set_value("History").run()
        self.assertEqual(len(app.success), 2)
        app.button(key="foreman_calendar_2026-11-17").click().run()
        self.assertEqual([item.value for item in app.success], [
            "Job #3 · JOB-C · 6 AM–2 PM — Covered by Sam",
        ])

    def test_calendar_selection_needs_coverage_and_history(self):
        app = AppTest.from_string(
            "import streamlit as st\n"
            "from datetime import date, datetime\n"
            "from zoneinfo import ZoneInfo\n"
            "from foreman_portal import render_job_filter\n"
            "@st.fragment\n"
            "def page():\n"
            "    jobs=[{'id':1,'work_date':date(2026,11,16),'status':'blanked','shift':'6-2PM'},\n"
            "          {'id':2,'work_date':date(2026,11,17),'status':'covered',"
            "'job_symbol':'JOB-A','extra_reason':None,'shift':'6-2PM','covering_name':'Alex'},\n"
            "          {'id':3,'work_date':date(2026,11,18),'status':'cancelled','shift':'6-2PM'},\n"
            "          {'id':4,'work_date':date(2026,11,14),'status':'offered','shift':'6-2PM'},\n"
            "          {'id':5,'work_date':date(2026,11,17),'status':'blanked','shift':'6-2PM'}]\n"
            "    shown=render_job_filter(jobs,datetime(2026,11,15,8,tzinfo=ZoneInfo('America/New_York')),"
            "ZoneInfo('America/New_York'))\n"
            "    st.write('Selected jobs: '+str([job['id'] for job in shown]))\n"
            "page()\n"
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.get("segmented_control")[0].value, "By date")
        self.assertEqual(app.get("segmented_control")[0].options[0], "By date")
        app.get("segmented_control")[0].set_value("Open jobs").run()
        self.assertIn("Selected jobs: [1, 5]", [item.value for item in app.markdown])
        app.get("segmented_control")[0].set_value("By date").run()
        self.assertFalse(app.exception)
        keys = [container.key for container in app.get("flex_container")]
        self.assertIn("foreman_day_open_unselected_2026-11-16", keys)
        self.assertIn("foreman_day_open_unselected_2026-11-17", keys)
        self.assertIn("foreman_day_neutral_unselected_2026-11-18", keys)
        self.assertEqual(app.button(key="foreman_calendar_2026-11-16").label, "**16**  \n1 open")
        self.assertEqual(app.button(key="foreman_calendar_2026-11-17").label, "**17**  \n1 open  \n1 filled")
        self.assertIn("**:red[Red: coverage needed] · :green[Green: filled jobs]**",
                      [item.value for item in app.markdown])
        app.button(key="foreman_calendar_2026-11-17").click().run()
        self.assertFalse(app.exception)
        self.assertIn("foreman_day_open_selected_2026-11-17",
                      [container.key for container in app.get("flex_container")])
        self.assertIn("Selected jobs: [2, 5]", [item.value for item in app.markdown])
        app.button(key="foreman_next_month").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["foreman_calendar_day"], date(2026, 12, 1))
        self.assertIn("December 2026", [item.value for item in app.subheader])
        self.assertIn("Selected jobs: []", [item.value for item in app.markdown])
        app.button(key="foreman_next_month").click().run()
        self.assertIn("January 2027", [item.value for item in app.subheader])
        app.button(key="foreman_previous_month").click().run()
        self.assertIn("December 2026", [item.value for item in app.subheader])
        app.button(key="foreman_this_month").click().run()
        self.assertIn("November 2026", [item.value for item in app.subheader])
        self.assertEqual(app.session_state["foreman_calendar_day"], date(2026, 11, 15))
        app.get("segmented_control")[0].set_value("History").run()
        self.assertFalse(app.exception)
        app.button(key="foreman_calendar_2026-11-17").click().run()
        self.assertFalse(app.exception)
        self.assertIn("Selected jobs: [2]", [item.value for item in app.markdown])
        self.assertIn("foreman_day_covered_selected_2026-11-17",
                      [container.key for container in app.get("flex_container")])
        self.assertNotIn("open", app.button(key="foreman_calendar_2026-11-17").label)
        app.button(key="foreman_calendar_2026-11-18").click().run()
        self.assertIn("Selected jobs: [3]", [item.value for item in app.markdown])
        app.button(key="foreman_next_month").click().run()
        self.assertIn("December 2026", [item.value for item in app.subheader])
        self.assertIn("Selected jobs: []", [item.value for item in app.markdown])

    def test_started_shifts_are_hidden_from_current_views_but_available_in_history(self):
        app = AppTest.from_string(
            "import streamlit as st\n"
            "from datetime import date, datetime\n"
            "from zoneinfo import ZoneInfo\n"
            "from foreman_portal import render_job_filter\n"
            "jobs = [\n"
            "    {'id': 1, 'work_date': date(2026, 11, 14), 'shift': '10-6AM', 'status': 'blanked'},\n"
            "    {'id': 2, 'work_date': date(2026, 11, 15), 'shift': '6-2PM', 'status': 'blanked'},\n"
            "    {'id': 3, 'work_date': date(2026, 11, 15), 'shift': '2-10PM', 'status': 'blanked'},\n"
            "    {'id': 4, 'work_date': date(2026, 11, 15), 'shift': '6-2PM', 'status': 'covered', "
            "'job_symbol': 'PAST', 'extra_reason': None, 'covering_name': 'Alex'},\n"
            "]\n"
            "shown = render_job_filter(jobs, datetime(2026, 11, 15, 11, tzinfo=ZoneInfo('UTC')), "
            "ZoneInfo('America/New_York'))\n"
            "st.write('Selected jobs: ' + str([job['id'] for job in shown]))\n"
        ).run()
        self.assertFalse(app.exception)
        self.assertIn("Selected jobs: [3]", [item.value for item in app.markdown])
        self.assertEqual(app.button(key="foreman_calendar_2026-11-15").label, "**15**  \n1 open")
        self.assertNotIn("foreman_calendar_2026-11-14", [button.key for button in app.button])
        self.assertTrue(app.button(key="foreman_previous_month").disabled)
        app.get("segmented_control")[0].set_value("Open jobs").run()
        self.assertIn("Selected jobs: [3]", [item.value for item in app.markdown])
        app.get("segmented_control")[0].set_value("History").run()
        self.assertIn("Selected jobs: [2, 4]", [item.value for item in app.markdown])
        app.button(key="foreman_calendar_2026-11-14").click().run()
        self.assertIn("Selected jobs: [1]", [item.value for item in app.markdown])
        app.button(key="foreman_previous_month").click().run()
        self.assertIn("October 2026", [item.value for item in app.subheader])
        app.get("segmented_control")[0].set_value("By date").run()
        self.assertIn("November 2026", [item.value for item in app.subheader])
        self.assertIn("Selected jobs: [3]", [item.value for item in app.markdown])
        self.assertFalse(app.exception)


class MyOvertimeTests(unittest.TestCase):
    def setUp(self):
        self.zone = ZoneInfo("America/New_York")
        self.now = datetime(2026, 11, 15, 8, 0, tzinfo=self.zone)

    def job(self, job_id, work_date, shift="6-2PM", status="Confirmed"):
        return {
            "Job #": job_id, "Date": work_date, "Shift": shift,
            "Job symbol": "SMV-04-SS", "My status": status,
            "Credited hours": Decimal(8) if status == "Confirmed" else Decimal(0),
        }

    def test_commitments_interest_and_closed_history_are_separate(self):
        jobs = [
            self.job(1, date(2026, 11, 17)),
            self.job(2, date(2026, 11, 16)),
            self.job(3, date(2026, 11, 16), status="Interested"),
            self.job(4, date(2026, 11, 14)),
            self.job(5, date(2026, 11, 17), status="Covered by another foreman"),
        ]
        groups = group_my_overtime(jobs, self.zone, self.now)
        self.assertEqual([row["Job #"] for row in groups["confirmed"]], [2, 1])
        self.assertEqual(groups["confirmed"][0]["Reminder"], "Starts in 22h 0m")
        self.assertEqual(groups["confirmed"][0]["Starts"], "11-16-2026 06:00 AM EST")
        self.assertEqual([row["Job #"] for row in groups["interested"]], [3])
        self.assertEqual({row["Job #"] for row in groups["past"]}, {4, 5})

    def test_overnight_remains_a_commitment_until_shift_end(self):
        job = self.job(1, date(2026, 11, 14), shift="10-6AM")
        before_end = datetime(2026, 11, 15, 5, 59, tzinfo=self.zone)
        groups = group_my_overtime([job], self.zone, before_end)
        self.assertEqual(groups["confirmed"][0]["Reminder"], "In progress")
        self.assertEqual(groups["confirmed"][0]["Ends"], "11-15-2026 06:00 AM EST")
        at_end = datetime(2026, 11, 15, 11, tzinfo=timezone.utc)
        groups = group_my_overtime([job], self.zone, at_end)
        self.assertEqual(groups["confirmed"], [])
        self.assertEqual(len(groups["past"]), 1)

    def test_expired_interest_and_empty_history(self):
        groups = group_my_overtime(
            [self.job(1, self.now.date(), status="Interested")], self.zone, self.now)
        self.assertEqual(groups["interested"], [])
        self.assertEqual(groups["past"][0]["My status"], "Unfilled shift started")
        self.assertEqual(group_my_overtime([], self.zone, self.now),
                         {"confirmed": [], "interested": [], "past": []})

    def test_reminder_ui_separates_commitments_and_interest(self):
        now = self.now

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        jobs = [
            self.job(1, date(2026, 11, 16)),
            self.job(2, date(2026, 11, 17), status="Interested"),
            self.job(3, date(2026, 11, 14)),
        ]
        with patch("foreman_portal.query", return_value=jobs), \
             patch("foreman_portal.psycopg.connect"), \
             patch("foreman_portal.refresh_confirmation_windows"), \
             patch("foreman_portal.overtime_totals", return_value=[
                 {"employee_number": "100001", "hours": Decimal(16)}
             ]), \
             patch("foreman_portal.report_timezone", return_value=self.zone), \
             patch("foreman_portal.datetime", Clock):
            app = AppTest.from_string(
                "from foreman_portal import render_my_coverage\n"
                "render_my_coverage('test-database', '100001')"
            ).run()
        self.assertFalse(app.exception)
        self.assertEqual([heading.value for heading in app.subheader], [
            "My overtime", "Upcoming coverage I agreed to work",
            "Jobs I'm interested in", "Past overtime & closed jobs",
        ])
        self.assertIn("Starts in 22h 0m", app.info[0].value)
        self.assertEqual(app.metric[0].value, "16")
        self.assertEqual(len(app.dataframe), 3)
        self.assertEqual(app.dataframe[0].value["Job #"].tolist(), [1])
        self.assertEqual(app.dataframe[1].value["Job #"].tolist(), [2])
        self.assertEqual(app.dataframe[2].value["Job #"].tolist(), [3])


class RankingTests(unittest.TestCase):
    def test_confirmation_deadlines_exact_tiers_and_shift_cap(self):
        now = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        for lead, window in [
            (timedelta(hours=25), timedelta(hours=12)),
            (timedelta(hours=24), timedelta(hours=2)),
            (timedelta(hours=6), timedelta(hours=2)),
            (timedelta(hours=5, minutes=59), timedelta(minutes=30)),
            (timedelta(minutes=10), timedelta(minutes=10)),
        ]:
            self.assertEqual(confirmation_deadline(now + lead, now), now + window)

    def test_hours_first_then_numeric_employee_number(self):
        people = [
            {"employee_number": "20", "hours": Decimal(8)},
            {"employee_number": "100", "hours": Decimal(0)},
            {"employee_number": "9", "hours": Decimal(0)},
        ]
        self.assertEqual([p["employee_number"] for p in rank_foremen(people)], ["9", "100", "20"])

    def test_only_interested_eligible_foremen_have_confirmation_priority(self):
        people = [
            {"employee_number": "1", "hours": 0, "interested": False, "eligible": True},
            {"employee_number": "2", "hours": 0, "interested": True, "eligible": False},
            {"employee_number": "3", "hours": 8, "interested": True, "eligible": True},
        ]
        self.assertEqual(preferred_foremen(people), (["3"], None))
        self.assertEqual(preferred_foremen([]), ([], None))


@unittest.skipUnless(os.environ.get("FOREMAN_INTEGRATION_TESTS") == "1",
                     "Set FOREMAN_INTEGRATION_TESTS=1 for rollback-only PostgreSQL/AppTest checks.")
class ForemanIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.database_url = os.environ["DATABASE_URL"]
        ensure_foreman_schema(self.database_url)
        self.connection = psycopg.connect(self.database_url)
        self.addCleanup(self.connection.close)
        self.addCleanup(self.connection.rollback)

        @contextmanager
        def connect(_database_url):
            yield self.connection

        self.patcher = patch("foreman_coverage.psycopg.connect", connect)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        cursor = self.connection.cursor()
        cursor.execute(
            """
            SELECT n::text FROM generate_series(998700,998999) n
            WHERE NOT EXISTS (SELECT 1 FROM overtime.users WHERE employee_number=n::text)
              AND NOT EXISTS (SELECT 1 FROM overtime.user_accounts WHERE username=n::text)
            ORDER BY n LIMIT 4
            """
        )
        self.numbers = [row[0] for row in cursor.fetchall()]
        self.assertEqual(len(self.numbers), 4)
        self.owner, self.senior, self.junior, self.other = self.numbers
        for number in self.numbers:
            cursor.execute(
                """
                INSERT INTO overtime.users
                    (employee_number,name,craft,shift,job_symbol,is_active)
                VALUES (%s,%s,%s,%s,'SMV-99-SS',TRUE)
                """,
                (number, "Integration Foreman " + number,
                 "Electrician" if number == self.other else "Foremen",
                 "6-2PM" if number == self.owner else "2-10PM"),
            )
            cursor.execute(
                """
                INSERT INTO overtime.user_accounts
                    (username,password_hash,role,employee_number,is_active)
                VALUES (%s,'not-a-login-password','user',%s,TRUE)
                """,
                (number, number),
            )
        self.work_date = date.today() + timedelta(days=14)
        while self.work_date.weekday() != 0:
            self.work_date += timedelta(days=1)

    def report(self, work_date=None):
        day = work_date or self.work_date
        count = report_time_off(self.database_url, username=self.owner,
                               start_date=day, end_date=day, reason="Private sick reason",
                               notes="Private note")
        self.assertEqual(count, 1)
        return self.connection.execute(
            "SELECT id FROM overtime.coverage_slots WHERE employee_number=%s AND work_date=%s",
            (self.owner, day),
        ).fetchone()[0]

    def totals(self, number):
        return next(p["hours"] for p in overtime_totals(self.connection.cursor())
                    if p["employee_number"] == number)

    def interest(self, number, job):
        set_interest(self.database_url, username=number, slot_id=job, interested=True)

    def test_report_immediately_posts_and_confirmation_credits_once(self):
        job = self.report()
        self.interest(self.senior, job)
        self.interest(self.junior, job)
        with self.assertRaisesRegex(ValueError, "preferred"):
            confirm_coverage(self.database_url, username=self.junior, slot_id=job)
        self.assertEqual(self.totals(self.senior), 0)
        confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        self.assertEqual(self.totals(self.senior), 8)
        with self.assertRaisesRegex(ValueError, "no longer open"):
            confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        self.assertEqual(self.totals(self.senior), 8)
        second_job = self.report(self.work_date + timedelta(days=1))
        self.interest(self.junior, second_job)
        self.interest(self.senior, second_job)
        with self.assertRaisesRegex(ValueError, "preferred"):
            confirm_coverage(self.database_url, username=self.senior, slot_id=second_job)
        confirm_coverage(self.database_url, username=self.junior, slot_id=second_job)
        self.assertEqual(self.totals(self.junior), 8)

    def test_active_window_not_bumped_and_timeout_advances_without_hours(self):
        job = self.report()
        self.interest(self.junior, job)
        self.interest(self.senior, job)
        with self.assertRaisesRegex(ValueError, "active confirmation"):
            confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        self.connection.execute(
            "UPDATE overtime.foreman_interests SET confirmation_deadline=CURRENT_TIMESTAMP "
            "- INTERVAL '1 minute' WHERE slot_id=%s AND employee_number=%s",
            (job, self.junior),
        )
        refresh_confirmation_windows(self.database_url)
        self.assertEqual(self.totals(self.junior), 0)
        self.assertEqual(self.connection.execute(
            "SELECT status FROM overtime.foreman_interests WHERE slot_id=%s AND employee_number=%s",
            (job, self.junior),
        ).fetchone()[0], "expired")
        with self.assertRaisesRegex(ValueError, "skipped"):
            self.interest(self.junior, job)
        confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        self.assertEqual(self.totals(self.senior), 8)

    def test_deadline_stays_fixed_and_my_overtime_shows_turn(self):
        job = self.report()
        self.interest(self.senior, job)
        deadline = self.connection.execute(
            "SELECT confirmation_deadline FROM overtime.foreman_interests "
            "WHERE slot_id=%s AND employee_number=%s", (job, self.senior),
        ).fetchone()[0]
        refresh_confirmation_windows(self.database_url)
        self.assertEqual(self.connection.execute(
            "SELECT confirmation_deadline FROM overtime.foreman_interests "
            "WHERE slot_id=%s AND employee_number=%s", (job, self.senior),
        ).fetchone()[0], deadline)
        app = AppTest.from_string(
            "import os\nfrom foreman_portal import render_my_coverage\n"
            f"render_my_coverage(os.environ['DATABASE_URL'], '{self.senior}')",
            default_timeout=60,
        ).run()
        self.assertFalse(app.exception)
        self.assertTrue(any("Your turn:" in warning.value for warning in app.warning))
        self.assertEqual(app.button(key=f"my_confirm_{job}").label, "Confirm I'll work")

    def test_all_timeouts_leave_job_open_and_preserve_skipped_history(self):
        job = self.report()
        self.interest(self.senior, job)
        self.interest(self.junior, job)
        for number in (self.senior, self.junior):
            self.connection.execute(
                "UPDATE overtime.foreman_interests SET confirmation_deadline=CURRENT_TIMESTAMP "
                "- INTERVAL '1 minute' WHERE slot_id=%s AND employee_number=%s",
                (job, number),
            )
            refresh_confirmation_windows(self.database_url)
        self.assertEqual(self.connection.execute(
            "SELECT status FROM overtime.coverage_slots WHERE id=%s", (job,)
        ).fetchone()[0], "blanked")
        self.assertEqual(self.totals(self.senior), 0)
        self.assertEqual(self.totals(self.junior), 0)
        app = AppTest.from_string(
            "import os\nfrom foreman_portal import render_my_coverage\n"
            f"render_my_coverage(os.environ['DATABASE_URL'], '{self.senior}')",
            default_timeout=60,
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.dataframe[0].value["My status"].tolist(), ["Window missed - skipped"])

    def test_no_commitment_from_interest_and_withdrawal_advances_priority(self):
        job = self.report()
        self.interest(self.senior, job)
        self.interest(self.junior, job)
        self.assertEqual(self.totals(self.senior), 0)
        set_interest(self.database_url, username=self.senior, slot_id=job, interested=False)
        confirm_coverage(self.database_url, username=self.junior, slot_id=job)
        self.assertEqual(self.totals(self.junior), 8)

    def test_foreman_authorization_duplicate_report_and_own_absence(self):
        with self.assertRaises(PermissionError):
            report_time_off(self.database_url, username=self.other, start_date=self.work_date,
                            end_date=self.work_date, reason="Other")
        job = self.report()
        with self.assertRaisesRegex(ValueError, "already reported"):
            self.report()
        with self.assertRaisesRegex(ValueError, "Own time off"):
            self.interest(self.owner, job)

    def test_scheduled_days_off_do_not_create_jobs(self):
        saturday = self.work_date + timedelta(days=5)
        self.assertEqual(report_time_off(self.database_url, username=self.owner,
                                        start_date=saturday, end_date=saturday, reason="Vacation"), 0)

    def test_regular_shift_and_confirmed_coverage_conflicts(self):
        job = self.report()
        self.connection.execute("UPDATE overtime.users SET shift='6-2PM' WHERE employee_number=%s",
                                (self.junior,))
        with self.assertRaisesRegex(ValueError, "regular shift"):
            self.interest(self.junior, job)
        self.interest(self.senior, job)
        confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        with self.assertRaisesRegex(ValueError, "confirmed coverage"):
            report_time_off(self.database_url, username=self.senior, start_date=self.work_date,
                            end_date=self.work_date, reason="Other")

    def test_availability_all_shifts_round_trip(self):
        save_availability(self.database_url, username=self.senior, availability={},
                          repeats_weekly=False, all_shifts=True, notification_method="Email")
        count = self.connection.execute(
            "SELECT count(*) FROM overtime.requests WHERE employee_number=%s "
            "AND request_type='overtime' AND status='approved' AND repeats_weekly",
            (self.senior,),
        ).fetchone()[0]
        self.assertEqual(count, 21)
        save_availability(self.database_url, username=self.senior, availability={},
                          repeats_weekly=False, all_shifts=False, notification_method="Email")
        count = self.connection.execute(
            "SELECT count(*) FROM overtime.requests WHERE employee_number=%s AND request_type='overtime'",
            (self.senior,),
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_overtime_history_reconciles_cancelled_and_reset_entries(self):
        job = self.report()
        self.interest(self.senior, job)
        confirm_coverage(self.database_url, username=self.senior, slot_id=job)
        script = (
            "import os\nfrom foreman_portal import render_overtime_totals\n"
            f"render_overtime_totals(os.environ['DATABASE_URL'], '{self.senior}')"
        )
        app = AppTest.from_string(script, default_timeout=60).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.selectbox(key="overtime_history_foreman").value, self.senior)
        history = app.dataframe[1].value
        self.assertEqual(history["Recorded hours"].astype(float).sum(), 8)
        self.assertEqual(history["Counts toward total"].astype(float).sum(), 8)
        self.assertEqual(history["Status"].tolist(), ["Confirmed"])
        self.connection.execute(
            "UPDATE overtime.coverage_offers SET status='cancelled_after_acceptance' WHERE slot_id=%s",
            (job,),
        )
        app.run()
        self.assertFalse(app.exception)
        history = app.dataframe[1].value
        self.assertEqual(history["Recorded hours"].astype(float).sum(), 8)
        self.assertEqual(history["Counts toward total"].astype(float).sum(), 0)
        self.assertEqual(history["Status"].tolist(), ["Cancelled after confirmation"])
        self.connection.execute(
            "UPDATE overtime.coverage_offers SET status='accepted' WHERE slot_id=%s", (job,))
        self.connection.execute(
            "INSERT INTO overtime.coverage_balance_resets (reset_by,created_at) "
            "VALUES (%s,CURRENT_TIMESTAMP + INTERVAL '1 second')", (self.senior,))
        app.run()
        self.assertFalse(app.exception)
        self.assertEqual(app.dataframe[1].value["Counts toward total"].astype(float).sum(), 0)
        app.selectbox(key="overtime_history_foreman").set_value(self.junior).run()
        self.assertFalse(app.exception)
        self.assertIn("No overtime history for this foreman.", [item.value for item in app.info])

    def test_portal_sections_and_private_report_reason(self):
        self.report()
        script = (
            "import os\n"
            "from foreman_portal import render_foreman_portal\n"
            f"render_foreman_portal(os.environ['DATABASE_URL'], '{self.senior}')\n"
        )
        app = AppTest.from_string(script, default_timeout=60).run()
        self.assertFalse(app.exception)
        self.assertFalse(app.error)
        self.assertEqual(app.get("segmented_control")[0].value, "Overtime needed")
        self.assertIn("Overtime needed", [heading.value for heading in app.subheader])
        self.assertEqual(len(app.metric), 0)
        text = " ".join(str(frame.value) for frame in app.dataframe)
        self.assertNotIn("Private sick reason", text)
        self.assertNotIn("Private note", text)
        self.assertFalse(any("Admin" in button.label for button in app.button))
        self.assertNotIn("Overtime totals", [heading.value for heading in app.subheader])
        for section in ["Report off work", "My availability", "My overtime", "Overtime totals", "My information"]:
            app.get("segmented_control")[0].set_value(section).run()
            self.assertFalse(app.exception, section)
            self.assertFalse(app.error, section)
            if section == "Overtime totals":
                table = app.dataframe[0].value
                self.assertEqual(table.loc[table["You"], "Employee number"].tolist(), [self.senior])
                order = list(zip(table["Hour totals"], table["Employee number"].map(int)))
                self.assertEqual(order, sorted(order))
                self.assertNotIn("Priority", table.columns)
                self.assertNotIn("Credited hours", table.columns)


if __name__ == "__main__":
    unittest.main()
