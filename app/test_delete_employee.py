import ast
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest


FIXTURE = """
import pandas as pd
import psycopg
import streamlit as st

IS_SUPERUSER = st.session_state.get("supervisor", True)
CURRENT_USERNAME = "signed-in-supervisor"
CURRENT_EMPLOYEE = "100001"
PROTECTED_SUPERUSER_USERNAME = "510070"
ROLE_LABELS = {"superuser": "Supervisor", "admin": "Admin", "user": "User"}

def display_craft(value):
    return value

if "employees" not in st.session_state:
    st.session_state.employees = [
        {"employee_number": number, "name": name, "craft": "Electrician",
         "job_symbol": "GMV-00-SS", "is_active": active}
        for number, name, active in [
            ("100001", "Current Supervisor", True),
            ("510070", "Protected Supervisor", True),
            ("100002", "Test One", True),
            ("100003", "Test Two", False),
            ("100004", "Another Supervisor", True),
            ("100005", "Employee Without Login", True),
        ]
    ]
    st.session_state.deleted = []
    st.session_state.audits = []

def db_query(sql, params=()):
    if "FROM overtime.users" in sql:
        return pd.DataFrame(st.session_state.employees)
    if "COUNT(*)" in sql:
        return pd.DataFrame({"count": [st.session_state.get("supervisor_count", 3)]})
    number = params[0]
    accounts = {
        "100001": ("signed-in-supervisor", "superuser"),
        "510070": ("510070", "superuser"),
        "100002": ("test-one", "user"),
        "100003": ("test-two", "user"),
        "100004": ("another-supervisor", "superuser"),
    }
    return pd.DataFrame(
        [accounts[number]] if number in accounts else [],
        columns=["username", "role"],
    )

def db_execute(sql, params):
    assert sql == "DELETE FROM overtime.users WHERE employee_number=%s"
    if st.session_state.get("delete_error") == "referenced":
        raise psycopg.errors.ForeignKeyViolation("History references this employee")
    if st.session_state.get("delete_error") == "database":
        raise psycopg.OperationalError("Database unavailable")
    st.session_state.deleted.append(params[0])
    st.session_state.employees = [
        row for row in st.session_state.employees
        if row["employee_number"] != params[0]
    ]

def audit_log(event, detail):
    st.session_state.audits.append((event, detail))
"""


class DeleteEmployeeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        function = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef) and node.name == "render_delete_employee"
        )
        cls.app_source = (
            FIXTURE + "\n" + ast.get_source_segment(source, function)
            + "\nrender_delete_employee()\n"
        )

    def make_app(self, supervisor=True, open_section=True):
        app = AppTest.from_string(self.app_source)
        app.session_state["supervisor"] = supervisor
        app.session_state["delete_employee_expander"] = open_section
        app.run()
        self.assertEqual(len(app.exception), 0)
        return app

    def select_employee(self, app, number):
        app.selectbox(key="delete_employee_selection").select(number).run()
        self.assertEqual(len(app.exception), 0)

    def test_section_is_supervisor_only_and_collapsed_by_default(self):
        app = self.make_app(supervisor=False)
        self.assertEqual(len(app.expander), 0)
        self.assertEqual(len(app.selectbox), 0)
        app = self.make_app(open_section=False)
        self.assertEqual(app.expander[0].label, "Delete employee")
        self.assertEqual(len(app.selectbox), 0)

    def test_no_default_selection_or_delete_action(self):
        app = self.make_app()
        self.assertIsNone(app.selectbox[0].value)
        self.assertEqual(len(app.button), 0)
        self.assertEqual(app.session_state["deleted"], [])
        self.assertIn("Test One · #100002", app.selectbox[0].options)
        self.assertIn("Test Two · #100003 (inactive)", app.selectbox[0].options)

    def test_preview_confirmation_and_target_change(self):
        app = self.make_app()
        self.select_employee(app, "100002")
        self.assertIn("**Test One** · #100002", [m.value for m in app.markdown])
        self.assertIn("Login: test-one · User", [c.value for c in app.caption])
        self.assertTrue(app.button[0].disabled)
        app.checkbox(key="confirm_employee_delete").check().run()
        self.assertFalse(app.button[0].disabled)
        self.select_employee(app, "100003")
        self.assertFalse(app.checkbox[0].value)
        self.assertTrue(app.button[0].disabled)
        self.assertEqual(app.session_state["deleted"], [])

    def test_confirmed_deletion_only_affects_selected_employee_and_is_audited(self):
        app = self.make_app()
        self.select_employee(app, "100002")
        app.checkbox[0].check().run()
        app.button(key="delete_employee_confirmed").click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.session_state["deleted"], ["100002"])
        self.assertEqual(
            app.session_state["audits"], [("employee_deleted", "100002")]
        )
        self.assertNotIn("Test One · #100002", app.selectbox[0].options)
        self.assertTrue(app.selectbox[0].value is None or app.button[0].disabled)

    def test_protected_self_and_last_supervisor_are_blocked(self):
        app = self.make_app()
        for number, message in [
            ("510070", "510070 is protected and cannot be deleted."),
            ("100001", "You cannot permanently delete your own account."),
        ]:
            self.select_employee(app, number)
            self.assertIn(message, [e.value for e in app.error])
            self.assertEqual(len(app.button), 0)
        app.session_state["supervisor_count"] = 1
        self.select_employee(app, "100004")
        self.assertIn("only Supervisor", app.error[0].value)
        self.assertEqual(len(app.button), 0)
        self.assertEqual(app.session_state["deleted"], [])

    def test_database_errors_are_visible_and_do_not_report_success(self):
        for error in ("referenced", "database"):
            with self.subTest(error=error):
                app = self.make_app()
                app.session_state["delete_error"] = error
                self.select_employee(app, "100002")
                app.checkbox[0].check().run()
                app.button[0].click().run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual(len(app.error), 1)
                self.assertEqual(len(app.success), 0)
                self.assertEqual(app.session_state["deleted"], [])
                self.assertEqual(app.session_state["audits"], [])

    def test_employee_without_login_and_empty_roster(self):
        app = self.make_app()
        self.select_employee(app, "100005")
        self.assertIn("No login account", [c.value for c in app.caption])
        app.session_state["employees"] = []
        app.run()
        self.assertEqual(len(app.exception), 0)
        self.assertIn("There are no employee records to delete.", [i.value for i in app.info])


if __name__ == "__main__":
    unittest.main()
