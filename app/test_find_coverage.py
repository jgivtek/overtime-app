import ast
import textwrap
import unittest
from datetime import date
from pathlib import Path

from streamlit.testing.v1 import AppTest


FIXTURE = """
from datetime import date, timedelta
import pandas as pd
import psycopg
import streamlit as st

IS_SUPERUSER = True
IS_ADMIN = False
CURRENT_CRAFTS = ["Electrician", "Machinist"]
CURRENT_USERNAME = "test-supervisor"
DATABASE_URL = "test-database"
emergency_enabled = True

def display_craft(value):
    return {"Carman": "CAM"}.get(value, value)

def short_name(value):
    return value

if "jobs" not in st.session_state:
    st.session_state.jobs = [
        {
            "Slot": number, "Date": day, "Shift": "2-10PM",
            "Craft": craft, "Job Symbol": "GMV-06-SS",
            "Employee #": str(number), "Employee": f"Employee {number}",
            "Status": status, "Admin note": "", "Full reason": "Vacation Day",
            "Absence reason": "Vacation Day",
            "Offer": 500 if status == "covered" else None,
            "Assigned cover": "Cover Employee" if status == "covered" else None,
        }
        for number, day, craft, status in [
            (1, date(2026, 11, 2), "Electrician", "blanked"),
            (2, date(2026, 11, 2), "Machinist", "blanked"),
            (3, date(2026, 11, 3), "Electrician", "blanked"),
            (4, date(2026, 11, 2), "Electrician", "offered"),
            (5, date(2026, 11, 2), "Electrician", "covered"),
            (6, date(2026, 11, 2), "Electrician", "cancelled"),
        ]
    ]
    st.session_state.sent = []
    st.session_state.outcomes = []

def db_query(query, params):
    st.session_state["queried_dates"] = (params[1], params[2])
    slots = pd.DataFrame(st.session_state.jobs).sort_values(["Date", "Craft", "Slot"])
    slots["Request type"] = "Absence coverage"
    if "Requested by" not in slots:
        slots["Requested by"] = None
    if "Extra reason" not in slots:
        slots["Extra reason"] = None
    return slots[(slots["Date"] >= params[1]) & (slots["Date"] <= params[2])]

def eligible_candidates(url, slot_id):
    if slot_id in (2, 4):
        return []
    return [{
        "employee_number": "101", "name": "Eligible Employee", "hours": 0,
        "gf_approval_state": "not_required",
    }]

def offer_coverage_slot(url, *, slot_id, employee_number, offered_by):
    assert url == DATABASE_URL
    assert offered_by == CURRENT_USERNAME
    st.session_state.sent.append((slot_id, employee_number))
    for job in st.session_state.jobs:
        if job["Slot"] == slot_id:
            job["Status"] = "offered"

def end_coverage_offer(url, *, offer_id, changed_by, outcome):
    assert offer_id == 500
    assert changed_by == CURRENT_USERNAME
    st.session_state.outcomes.append(outcome)
    for job in st.session_state.jobs:
        if job["Offer"] == offer_id:
            job["Status"] = "blanked"
            job["Offer"] = None

def broadcast_coverage_slot(url, *, slot_id, broadcast_by):
    st.session_state.sent.append((slot_id, "broadcast"))
    return 1
"""


class FindCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        function = next(
            node
            for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef)
            and node.name == "render_coverage_admin_panel"
        )
        start = next(
            index
            for index, node in enumerate(function.body)
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "coverage_expander"
        )
        body = "\n".join(
            ast.unparse(node) for node in function.body[start:]
        )
        cls.app_source = (
            FIXTURE + "\ndef render_jobs():\n"
            + textwrap.indent(body, "    ") + "\nrender_jobs()\n"
        )

    def setUp(self):
        self.app = AppTest.from_string(self.app_source)
        self.app.session_state["coverage_report_date_range"] = (
            date(2026, 11, 2),
            date(2026, 11, 3),
        )
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)

    def open_section(self, key):
        self.app.session_state[key] = True
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)

    def section(self, label):
        return next(item for item in self.app.expander if item.label == label)

    def test_offer_actions_and_dates_start_visible_without_opening_dropdowns(self):
        app = self.app
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.expander[0].label, "Send overtime offers - action required")
        self.assertTrue(app.expander[0].proto.expanded)
        self.assertTrue(self.section("Open jobs - send overtime offers").proto.expanded)
        self.assertEqual(len(app.date_input), 1)
        self.assertIn("coverage_offer_1", [button.key for button in app.button])
        self.assertEqual(app.warning[0].value, "3 openings have no pending offer.")
        self.assertFalse(self.section("Awaiting responses").proto.expanded)
        self.assertFalse(self.section("Filled jobs").proto.expanded)

    def test_shared_dropdown_can_still_be_collapsed(self):
        self.app.session_state["coverage_management_expander"] = False
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(len(self.app.expander), 1)
        self.assertEqual(len(self.app.date_input), 0)
        self.assertEqual(len(self.app.button), 0)

    def test_shared_filter_applies_to_all_sections_and_report(self):
        self.open_section("coverage_awaiting_responses")
        self.open_section("coverage_filled_jobs")
        self.app.date_input(key="coverage_report_date_range").set_value(
            (date(2026, 11, 3), date(2026, 11, 3))
        ).run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.session_state["queried_dates"],
            (date(2026, 11, 3), date(2026, 11, 3)),
        )
        self.assertIn("Electrician: 1 needed", self.section("Open jobs - send overtime offers").caption[0].value)
        self.assertEqual(self.app.warning[0].value, "1 opening has no pending offer.")
        self.assertIn("0 jobs awaiting", self.section("Awaiting responses").caption[0].value)
        self.assertEqual(self.section("Filled jobs").caption[0].value, "0 filled jobs")
        self.assertEqual(
            [item.label for item in self.section("Open jobs - send overtime offers").expander],
            ["Tuesday 11-03-2026"],
        )
        self.assertEqual(len(self.app.get("download_button")), 1)
        self.assertIn(
            "These dates apply to all sections below",
            self.app.expander[0].caption[0].value,
        )

    def test_partial_and_empty_date_ranges_show_guidance_inside_shared_dropdown(self):
        self.app.date_input(key="coverage_report_date_range").set_value(
            (date(2026, 11, 3),)
        ).run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertIn(
            "Select a valid start and end date",
            self.app.expander[0].info[0].value,
        )
        self.assertEqual(len(self.app.expander), 1)
        self.app.date_input(key="coverage_report_date_range").set_value(
            (date(2026, 12, 1), date(2026, 12, 2))
        ).run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.expander[0].info[0].value,
            "No active coverage jobs for the selected dates.",
        )

    def test_needs_are_visible_grouped_by_date_without_status_selector(self):
        self.assertEqual(
            self.section("Open jobs - send overtime offers").caption[0].value,
            "Electrician: 2 needed · Machinist: 1 needed · "
            "1 waiting for an answer · 1 filled",
        )
        self.assertEqual(len(self.app.segmented_control), 0)
        self.assertEqual(
            [item.label for item in self.app.expander],
            [
                "Send overtime offers - action required",
                "Open jobs - send overtime offers",
                "Monday 11-02-2026", "Tuesday 11-03-2026",
                "Awaiting responses", "Filled jobs",
            ],
        )
        self.assertEqual(
            [button.key for button in self.app.button if button.label == "Send overtime offer"],
            ["coverage_offer_1", "coverage_offer_3"],
        )
        self.assertNotIn("coverage_reopen_5", [b.key for b in self.app.button])

    def test_no_candidates_have_an_explicit_explanation(self):
        self.assertIn(
            "Select an eligible employee below, then select Send overtime offer. "
            "The job is filled only when they accept.",
            self.section("Open jobs - send overtime offers").caption[1].value,
        )
        message = next(
            item.value for item in self.app.info
            if item.value.startswith("No eligible employees.")
        )
        for requirement in ("same-craft", "availability", "rest", "already offered"):
            self.assertIn(requirement, message)
        self.assertNotIn("coverage_offer_2", [b.key for b in self.app.button])

    def test_needed_counts_use_display_crafts_and_exclude_other_statuses(self):
        jobs = self.app.session_state["jobs"]
        for job in jobs:
            job["Craft"] = "Carman" if job["Slot"] != 3 else "Car Inspector"
        self.app.session_state["jobs"] = jobs
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.section("Open jobs - send overtime offers").caption[0].value,
            "CAM: 2 needed · Car Inspector: 1 needed · "
            "1 waiting for an answer · 1 filled",
        )

    def test_extra_staffing_is_not_presented_as_absence_coverage(self):
        jobs = self.app.session_state["jobs"]
        jobs[0].update({
            "Employee": "Extra employee", "Employee #": None, "Job Symbol": None,
            "Extra reason": "Special inspection", "Requested by": "Shift manager",
        })
        self.app.session_state["jobs"] = jobs
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        text = " ".join(m.value for m in self.app.markdown)
        self.assertIn("Extra Electrician employee", text)
        self.assertIn("Reason: Special inspection", text)
        self.assertIn("Requested by: Shift manager", text)
        self.assertNotIn("Extra employee is", text)
        self.assertNotIn("Employee #None", " ".join(c.value for c in self.app.caption))
        self.assertIn("coverage_offer_1", [b.key for b in self.app.button])
        self.assertIn(
            "Electrician: 2 needed",
            self.section("Open jobs - send overtime offers").caption[0].value,
        )

    def test_sending_offer_moves_job_to_awaiting_responses(self):
        self.app.button(key="coverage_offer_1").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.app.session_state["sent"], [(1, "101")])
        self.assertIn(
            "Electrician: 1 needed · Machinist: 1 needed",
            self.section("Open jobs - send overtime offers").caption[0].value,
        )
        self.open_section("coverage_awaiting_responses")
        self.assertTrue(
            any("2 jobs awaiting a response" in c.value for c in self.app.caption)
        )
        waiting = self.section("Awaiting responses")
        self.assertIn("coverage_offer_1", [b.key for b in waiting.button])

    def test_filled_jobs_preserve_reopen_and_no_show_actions(self):
        self.open_section("coverage_filled_jobs")
        self.assertEqual(
            [button.key for button in self.section("Filled jobs").button],
            ["coverage_reopen_5", "coverage_no_show_5"],
        )
        self.app.button(key="coverage_reopen_5").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.session_state["outcomes"], ["cancelled_after_acceptance"]
        )
        self.assertIn(
            "Electrician: 3 needed · Machinist: 1 needed",
            self.section("Open jobs - send overtime offers").caption[0].value,
        )

    def test_status_sections_start_collapsed_as_separate_dropdowns(self):
        self.app.session_state["coverage_jobs_expander"] = False
        app = self.app.run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(
            [item.label for item in app.expander[0].expander],
            ["Open jobs - send overtime offers", "Awaiting responses", "Filled jobs"],
        )
        self.assertTrue(all(not item.proto.expanded for item in app.expander[1:]))
        self.assertEqual(len(app.button), 0)
        app.session_state["coverage_jobs_expander"] = True
        app.run()
        self.assertEqual(
            [item.label for item in self.section("Open jobs - send overtime offers").expander],
            ["Monday 11-02-2026", "Tuesday 11-03-2026"],
        )

    def test_waiting_and_filled_jobs_work_with_needs_section_closed(self):
        self.app.session_state["coverage_jobs_expander"] = False
        self.app.session_state["coverage_awaiting_responses"] = True
        self.app.session_state["coverage_filled_jobs"] = True
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(len(self.section("Open jobs - send overtime offers").markdown), 0)
        self.assertTrue(
            any("Waiting for an answer" in m.value for m in self.section("Awaiting responses").markdown)
        )
        self.assertIn(
            "coverage_reopen_5", [b.key for b in self.section("Filled jobs").button]
        )
        self.assertNotIn("coverage_offer_1", [b.key for b in self.app.button])
        self.app.button(key="coverage_reopen_5").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.session_state["outcomes"], ["cancelled_after_acceptance"]
        )

    def test_no_show_and_emergency_broadcast_remain_available(self):
        self.open_section("coverage_filled_jobs")
        self.app.button(key="coverage_no_show_5").click().run()
        self.assertEqual(self.app.session_state["outcomes"], ["no_show"])
        self.assertTrue(self.app.button(key="coverage_broadcast_1").disabled)
        self.app.checkbox(key="confirm_emergency_1").check().run()
        self.app.button(key="coverage_broadcast_1").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.app.session_state["sent"], [(1, "broadcast")])

    def test_empty_needs_do_not_hide_waiting_or_filled_jobs(self):
        self.app.session_state["jobs"] = [
            job for job in self.app.session_state["jobs"]
            if job["Status"] != "blanked"
        ]
        self.app.run()
        self.assertIn(
            "No jobs need coverage for the selected days.",
            [item.value for item in self.app.info],
        )
        self.assertEqual(
            self.app.warning[0].value,
            "No openings need a new offer for the selected dates.",
        )
        self.assertEqual(
            self.section("Open jobs - send overtime offers").caption[0].value,
            "0 jobs need coverage · 1 waiting for an answer · 1 filled",
        )
        self.open_section("coverage_awaiting_responses")
        self.open_section("coverage_filled_jobs")
        self.assertTrue(any("Waiting for an answer" in m.value for m in self.app.markdown))
        self.assertIn("coverage_reopen_5", [b.key for b in self.app.button])


if __name__ == "__main__":
    unittest.main()
