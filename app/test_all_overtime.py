import ast
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest


FIXTURE = """
from datetime import date, timedelta
from types import SimpleNamespace
import pandas as pd
import streamlit as st

CURRENT_EMPLOYEE = "test-employee"
DATABASE_URL = "test-database"
AVAILABILITY_DAYS = [
    "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"
]
selected_user_section = "Set days I am available to work"
employee = {"craft": "Electrician"}

if "saved" not in st.session_state:
    st.session_state.saved = []
    st.session_state.writes = 0

def get_availability_date(weekday, repeats):
    start = date.today() - timedelta(days=date.today().weekday())
    result = start + timedelta(days=[
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
    ].index(weekday))
    if repeats and result < date.today():
        result += timedelta(days=7)
    return result

def db_query(sql, params):
    return pd.DataFrame(st.session_state.saved, columns=[
        "employee_number", "request_date", "shift", "craft", "availability_day",
        "repeats_weekly", "notification_method"
    ])

class Cursor:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, sql, params):
        assert "DELETE FROM overtime.requests" in sql
        st.session_state.saved = []
        st.session_state.writes += 1
    def executemany(self, sql, rows):
        assert "INSERT INTO overtime.requests" in sql
        st.session_state.saved = [
            dict(zip([
                "employee_number", "request_date", "shift", "craft",
                "availability_day", "repeats_weekly", "notification_method"
            ], row)) for row in rows
        ]

class Connection:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def cursor(self): return Cursor()

psycopg = SimpleNamespace(connect=lambda url: Connection())
"""


class AllOvertimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        section = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == (
                "selected_user_section == 'Set days I am available to work'"
            )
            and any(
                isinstance(child, ast.FunctionDef)
                and child.name == "select_all_overtime"
                for child in ast.walk(node)
            )
        )
        cls.source = FIXTURE + "\n" + ast.get_source_segment(source, section)

    def setUp(self):
        self.app = AppTest.from_string(self.source).run()
        self.assertEqual(len(self.app.exception), 0)

    def enable_and_save(self):
        self.app.toggle[0].set_value(True).run()
        self.app.radio(key="overtime_notification_method").set_value("Email")
        self.app.button[0].click().run()
        self.assertEqual(len(self.app.exception), 0)

    def test_toggle_selects_all_but_requires_submit_and_contact_method(self):
        self.assertFalse(self.app.toggle[0].value)
        self.app.toggle[0].set_value(True).run()
        self.assertEqual(self.app.session_state["writes"], 0)
        self.assertTrue(self.app.radio[0].disabled)
        self.assertEqual(self.app.radio[0].value, "Every week")
        self.assertTrue(all(p.disabled for p in self.app.pills))
        self.assertTrue(all(p.value == ["6-2", "2-10", "10-6"] for p in self.app.pills))
        self.app.button[0].click().run()
        self.assertEqual(self.app.session_state["writes"], 0)
        self.assertIn("Select Email", self.app.error[0].value)

    def test_saves_exactly_twenty_one_weekly_shift_preferences(self):
        self.enable_and_save()
        saved = self.app.session_state["saved"]
        self.assertEqual(len(saved), 21)
        self.assertEqual(len({(r["availability_day"], r["shift"]) for r in saved}), 21)
        self.assertTrue(all(r["repeats_weekly"] and r["notification_method"] == "Email" for r in saved))
        self.assertEqual({r["shift"] for r in saved}, {"6-2PM", "2-10PM", "10-6AM"})
        reloaded = AppTest.from_string(self.source)
        reloaded.session_state["saved"] = saved
        reloaded.run()
        self.assertEqual(len(reloaded.exception), 0)
        self.assertTrue(reloaded.toggle[0].value)

    def test_switching_off_allows_customizing_without_losing_saved_preferences(self):
        self.enable_and_save()
        self.app.toggle[0].set_value(False).run()
        self.assertFalse(self.app.radio[0].disabled)
        self.assertTrue(all(not p.disabled for p in self.app.pills))
        self.assertEqual(len(self.app.session_state["saved"]), 21)
        self.app.pills[0].set_value(["2-10"])
        self.app.button[0].click().run()
        self.assertEqual(len(self.app.session_state["saved"]), 19)
        self.assertFalse(self.app.toggle[0].value)

    def test_never_available_clears_all_preferences(self):
        self.enable_and_save()
        self.app.toggle[0].set_value(False).run()
        self.app.radio[0].set_value("I am never available for overtime.").run()
        self.assertEqual(len(self.app.exception), 0)
        self.assertEqual(self.app.session_state["saved"], [])
        self.assertFalse(self.app.toggle[0].value)
        self.assertTrue(all(p.value == [] for p in self.app.pills))


if __name__ == "__main__":
    unittest.main()
