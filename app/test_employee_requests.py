import ast
import unittest
from datetime import date
from pathlib import Path

from streamlit.testing.v1 import AppTest


FIXTURE = """
from datetime import date, datetime, timedelta
import pandas as pd
import psycopg
import streamlit as st

IS_SUPERUSER = True
IS_ADMIN = False
CURRENT_USERNAME = "test-supervisor"
DATABASE_URL = "test-database"
selected_admin_section = "Employee availability & report-offs"
pages = {"Admin Panel": st.container()}

def display_craft(value):
    return value

def display_availability(day, repeats, request_date):
    return day

if "requests" not in st.session_state:
    st.session_state.requests = [
        {
            "Request #": request_id,
            "Employee Number": str(100 + request_id),
            "Employee": name,
            "Type": request_type,
            "Date": request_date,
            "Reason": "Personal" if request_type == "report_off" else None,
            "Shift": "6-2PM",
            "Craft": craft,
            "Availability Day": "Monday",
            "Repeats Weekly": False,
            "Notify Via": "Email",
            "Notes": "Individual request notes",
            "Submitted": datetime(2026, 11, 1, 8, request_id),
        }
        for request_id, name, request_type, request_date, craft in [
            (1, "First Employee", "report_off", date(2026, 11, 2), "Electrician"),
            (2, "Second Employee", "overtime", date(2026, 11, 2), "Machinist"),
            (3, "Third Employee", "report_off", date(2026, 11, 2), "Electrician"),
            (4, "Fourth Employee", "report_off", date(2026, 11, 3), None),
        ]
    ]
    st.session_state.decisions = []
    st.session_state.reviewed = []
    st.session_state.auto_review = False

def db_query(sql, params=None):
    if "SELECT availability_auto_review" in sql:
        return pd.DataFrame([{"availability_auto_review": st.session_state.auto_review}])
    assert params[2:] == (IS_SUPERUSER, CURRENT_USERNAME)
    if "r.status = 'pending'" in sql:
        assert (
            "ORDER BY r.request_date, COALESCE(r.craft, u.craft), "
            "r.submitted_at, r.id"
        ) in sql
        rows = [
            row for row in st.session_state.requests
            if params[0] is None or params[0] <= row["Date"] <= params[1]
        ]
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows).sort_values(
            ["Date", "Craft", "Submitted", "Request #"]
        )
    return pd.DataFrame([
        row for row in st.session_state.reviewed
        if params[0] is None or params[0] <= row["Date"] <= params[1]
    ])

def set_availability_auto_review(url, *, enabled, changed_by):
    assert changed_by == CURRENT_USERNAME
    if st.session_state.get("settings_error"):
        raise ValueError("Test settings failure")
    st.session_state.auto_review = enabled

def review_availability_requests(url, *, reviewed_by, start_date=None, end_date=None):
    ids = [
        row["Request #"] for row in st.session_state.requests
        if row["Type"] == "overtime"
        and (start_date is None or start_date <= row["Date"] <= end_date)
    ]
    for request_id in ids:
        review_employee_request(url, request_id=request_id, reviewed_by=reviewed_by)
    return len(ids)

def review_employee_request(url, *, request_id, reviewed_by, dismiss_reason=None):
    assert url == DATABASE_URL
    assert reviewed_by == CURRENT_USERNAME
    if st.session_state.get("review_error"):
        raise ValueError("This request is no longer pending.")
    if dismiss_reason is not None:
        assert dismiss_reason.strip()
    status = "approved" if dismiss_reason is None else "rejected"
    st.session_state.decisions.append((request_id, status))
    request = next(
        row for row in st.session_state.requests
        if row["Request #"] == request_id
    )
    st.session_state.reviewed.append({
        "Request #": request_id,
        "Employee Number": request["Employee Number"],
        "Type": request["Type"],
        "Date": request["Date"],
        "Status": status,
        "Reviewed By": reviewed_by,
        "Reviewed At": datetime(2026, 11, 2, 9),
    })
    st.session_state.requests = [
        row for row in st.session_state.requests
        if row["Request #"] != request_id
    ]
    return "Request recorded." if dismiss_reason is None else "Duplicate/error dismissed."
"""


class EmployeeRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        tree = ast.parse(source)
        section = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and ast.unparse(node.test).startswith(
                "selected_admin_section == 'Employee availability & report-offs'"
            )
        )
        cls.app_source = FIXTURE + "\n" + ast.get_source_segment(source, section)

    def setUp(self):
        self.app = AppTest.from_string(self.app_source)
        self.app.session_state["employee_request_date_range"] = (
            date(2026, 11, 2), date(2026, 11, 3),
        )
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)

    def open_day(self, day, request_type=None):
        for kind in (request_type,) if request_type else ("report_off", "overtime"):
            self.app.session_state[f"employee_requests_{kind}_day_{day}"] = True
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)

    def day_labels(self):
        return [
            expander.label
            for expander in self.app.expander
            if expander.label != "Reviewed Requests"
        ]

    def request_buttons(self):
        return [button for button in self.app.button if button.key and button.key.startswith("accept_")]

    def test_controls_are_visible_without_an_outer_requests_dropdown(self):
        self.assertNotIn("Employee Requests", [item.label for item in self.app.expander])
        self.assertNotIn("Employee availability & report-offs", [item.label for item in self.app.expander])
        self.assertEqual(len(self.app.form), 1)
        self.assertNotIn("Filter requests by date", [item.label for item in self.app.toggle])
        self.assertEqual(self.app.date_input[0].label, "Request dates from / to")
        self.assertFalse(self.app.button(key="bulk_review_availability").disabled)

    def test_dates_group_across_crafts_and_start_collapsed(self):
        self.assertEqual(
            self.day_labels(),
            [
                "Monday 11-02-2026",
                "Tuesday 11-03-2026",
                "Monday 11-02-2026",
            ],
        )
        self.assertEqual(len(self.request_buttons()), 0)
        self.assertEqual(self.app.expander[-1].label, "Reviewed Requests")

    def test_sections_have_counts_and_availability_controls_are_not_in_calloffs(self):
        self.assertEqual(
            [item.value for item in self.app.subheader],
            [
                "Call-offs & time off - coverage needed (3)",
                "Overtime availability - willing to work (1)",
            ],
        )
        calloffs = next(
            item for item in self.app
            if item.type == "flex_container" and len(item.subheader) == 1
            and item.subheader[0].value.startswith("Call-offs") and len(item.expander) == 2
        )
        availability = next(
            item for item in self.app
            if item.type == "flex_container" and len(item.subheader) == 1
            and len(item.form) == 1
        )
        self.assertEqual(len(calloffs.form), 0)
        self.assertEqual(len(calloffs.button), 0)
        self.assertEqual(
            [button.key for button in availability.button if button.key == "bulk_review_availability"],
            ["bulk_review_availability"],
        )
        self.assertEqual(len(availability.expander), 1)

    def test_same_date_opens_independently_for_each_request_type(self):
        self.open_day("2026-11-02", "report_off")
        self.assertEqual(
            [button.key for button in self.request_buttons()], ["accept_1", "accept_3"]
        )
        self.open_day("2026-11-02", "overtime")
        self.assertEqual(
            [button.key for button in self.request_buttons()],
            ["accept_1", "accept_3", "accept_2"],
        )
        self.app.session_state["employee_requests_report_off_day_2026-11-02"] = False
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual([button.key for button in self.request_buttons()], ["accept_2"])

    def test_opening_day_shows_only_its_individual_requests(self):
        self.open_day("2026-11-02")
        self.assertEqual(
            [button.key for button in self.request_buttons()],
            ["accept_1", "accept_3", "accept_2"],
        )
        captions = " ".join(caption.value for caption in self.app.caption)
        self.assertIn("reported off on Monday 11-02-2026", captions)
        self.assertIn("is available for overtime on Monday 11-02-2026", captions)
        self.assertIn("Individual request notes", captions)
        self.assertIn("2 pending requests", captions)
        self.assertIn("1 pending request", captions)
        self.assertNotIn("#104", captions)
        headings = [item.value for item in self.app.markdown]
        for label in ("Employee, craft, shift", "Reason", "Submitted", "Accept", "Deny"):
            self.assertNotIn(f"**{label}**", headings)

    def test_days_can_be_opened_independently(self):
        self.open_day("2026-11-03")
        self.assertEqual(
            [button.key for button in self.request_buttons()], ["accept_4"]
        )
        self.assertIn("#### No craft", [item.value for item in self.app.markdown])
        self.open_day("2026-11-02")
        self.assertEqual(len(self.request_buttons()), 4)

    def test_availability_label_and_bulk_review_do_not_process_absences(self):
        self.open_day("2026-11-02")
        self.assertEqual(self.app.button(key="accept_2").label, "Mark as reviewed")
        self.assertEqual(self.app.button(key="accept_1").label, "Find coverage")
        self.app.button(key="bulk_review_availability").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.app.session_state["decisions"], [(2, "approved")])
        self.assertTrue(self.app.button(key="bulk_review_availability").disabled)
        self.assertEqual(len(self.app.session_state["requests"]), 3)
        self.assertEqual(
            [item.value for item in self.app.subheader],
            [
                "Call-offs & time off - coverage needed (3)",
                "Overtime availability - willing to work (0)",
            ],
        )
        self.assertIn(
            "No pending availability submissions for the selected dates.",
            [item.value for item in self.app.info],
        )

    def test_date_filter_applies_to_pending_bulk_and_reviewed_requests(self):
        self.app.date_input(key="employee_request_date_range").set_value(
            (date(2026, 11, 3), date(2026, 11, 3))
        ).run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.day_labels(), ["Tuesday 11-03-2026"])
        self.assertTrue(self.app.button(key="bulk_review_availability").disabled)
        self.app.date_input(key="employee_request_date_range").set_value(
            (date(2026, 11, 2), date(2026, 11, 2))
        ).run()
        self.app.button(key="bulk_review_availability").click().run()
        self.app.session_state["reviewed_requests_expander"] = True
        self.app.run()
        self.assertEqual(self.app.dataframe[0].value["Request #"].tolist(), [2])
        self.app.date_input(key="employee_request_date_range").set_value(
            (date(2026, 11, 3), date(2026, 11, 3))
        ).run()
        self.assertEqual(len(self.app.dataframe), 0)
        self.assertIn("No reviewed requests.", [item.value for item in self.app.info])

    def test_calendar_is_first_control_and_partial_dates_require_completion(self):
        controls = [
            item.type for item in self.app
            if item.type in ("date_input", "toggle", "button")
        ]
        self.assertEqual(controls[0], "date_input")
        self.app.date_input(key="employee_request_date_range").set_value(
            (date(2026, 11, 2),)
        ).run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertIn("Select a valid start and end date", self.app.info[0].value)
        self.assertEqual(len(self.request_buttons()), 0)

    def test_auto_review_is_off_by_default_and_explicitly_saved(self):
        toggle = next(item for item in self.app.toggle if item.label.startswith("Automatically"))
        self.assertFalse(toggle.value)
        toggle.set_value(True)
        self.assertFalse(self.app.session_state["auto_review"])
        next(button for button in self.app.button if button.label == "Save automatic review").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertTrue(self.app.session_state["auto_review"])
        self.assertEqual(self.app.session_state["decisions"], [])
        next(item for item in self.app.toggle if item.label.startswith("Automatically")).set_value(False)
        next(button for button in self.app.button if button.label == "Save automatic review").click().run()
        self.assertFalse(self.app.session_state["auto_review"])

    def test_auto_review_save_failure_is_visible(self):
        self.app.session_state["settings_error"] = True
        next(item for item in self.app.toggle if item.label.startswith("Automatically")).set_value(True)
        next(button for button in self.app.button if button.label == "Save automatic review").click().run()
        self.assertIn("Could not save automatic review", self.app.error[0].value)
        self.assertFalse(self.app.session_state["auto_review"])

    def test_record_and_dismiss_preserve_individual_actions_and_history(self):
        self.open_day("2026-11-02")
        self.app.button(key="accept_1").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.app.session_state["decisions"], [(1, "approved")])
        self.assertIn("1 pending request", [caption.value for caption in self.app.caption])
        self.dismiss_request(2)
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.session_state["decisions"], [(1, "approved"), (2, "rejected")]
        )
        self.assertIn(
            "1 pending request", [caption.value for caption in self.app.caption]
        )
        self.app.session_state["reviewed_requests_expander"] = True
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(
            self.app.dataframe[0].value["Status"].tolist(), ["approved", "rejected"]
        )

    def test_day_disappears_when_empty_and_empty_list_is_explicit(self):
        self.open_day("2026-11-03")
        self.dismiss_request(4)
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.day_labels(), ["Monday 11-02-2026", "Monday 11-02-2026"])
        self.app.session_state["requests"] = []
        self.app.run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.day_labels(), [])
        self.assertIn("No pending requests.", [item.value for item in self.app.info])

    def dismiss_request(self, request_id):
        self.app.toggle(key=f"dismiss_{request_id}").set_value(True).run()
        self.assertTrue(self.app.button(key=f"deny_{request_id}").disabled)
        self.app.text_input(key=f"dismiss_reason_{request_id}").set_value("Duplicate entry").run()
        self.assertTrue(self.app.button(key=f"deny_{request_id}").disabled)
        self.app.checkbox(key=f"confirm_dismiss_{request_id}").check().run()
        self.app.button(key=f"deny_{request_id}").click().run()

    def test_action_labels_and_errors(self):
        self.open_day("2026-11-02")
        self.assertEqual(self.app.button(key="accept_1").label, "Find coverage")
        self.assertEqual(self.app.button(key="accept_2").label, "Mark as reviewed")
        self.app.session_state["review_error"] = True
        self.app.button(key="accept_1").click().run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertIn("no longer pending", self.app.error[0].value)
        self.assertEqual(self.app.session_state["decisions"], [])


if __name__ == "__main__":
    unittest.main()
