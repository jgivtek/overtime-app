import ast
import os
import unittest
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from streamlit.testing.v1 import AppTest

from coverage_workflow import (
    automatic_fallback_pass,
    create_extra_staffing_request,
    eligible_candidates,
    end_coverage_offer,
    offer_coverage_slot,
    respond_to_offer,
    withdraw_accepted_offer,
)


@unittest.skipUnless(os.environ.get("DATABASE_URL"), "Requires PostgreSQL")
class ExtraStaffingDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["DATABASE_URL"]
        self.conn = psycopg.connect(self.url)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.token = uuid4().hex
        self.actor = "extra-supervisor-" + self.token
        self.candidate = "extra-candidate-" + self.token
        self.account = "extra-account-" + self.token
        self.craft = "Extra test craft " + self.token
        self.other_craft = "Other test craft " + self.token
        self.work_date = date.today() + timedelta(days=14)
        self.conn.execute(
            "INSERT INTO overtime.crafts (craft_name, prefix) VALUES (%s, 'ZZA'), (%s, 'ZZB')",
            (self.craft, self.other_craft),
        )
        self.conn.execute(
            "INSERT INTO overtime.user_accounts (username, password_hash, role) "
            "VALUES (%s, 'test', 'superuser')", (self.actor,),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.users
                (employee_number, name, craft, shift, job_symbol)
            VALUES (%s, 'Extra candidate', %s, '6-2PM', 'GMV-00-SS')
            """,
            (self.candidate, self.craft),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.user_accounts
                (username, password_hash, role, employee_number)
            VALUES (%s, 'test', 'user', %s)
            """,
            (self.account, self.candidate),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.requests
                (employee_number, request_type, request_date, shift, craft,
                 availability_day, repeats_weekly, notification_method)
            VALUES (%s, 'overtime', %s, '2-10PM', %s, %s, TRUE, 'Email')
            """,
            (self.candidate, self.work_date, self.craft, self.work_date.strftime("%A")),
        )
        self.connect_patch = patch(
            "coverage_workflow.psycopg.connect", side_effect=lambda url: nullcontext(self.conn)
        )
        self.connect_patch.start()
        self.addCleanup(self.connect_patch.stop)

    def create(self, **overrides):
        args = dict(
            created_by=self.actor, requested_by="Shift manager",
            reason="Special inspection", craft=self.craft,
            work_date=self.work_date, shift="2-10PM",
        )
        args.update(overrides)
        return create_extra_staffing_request(self.url, **args)

    def status(self, slot):
        return self.conn.execute(
            "SELECT status FROM overtime.coverage_slots WHERE id=%s", (slot,)
        ).fetchone()[0]

    def offer(self, slot):
        return offer_coverage_slot(
            self.url, slot_id=slot, employee_number=self.candidate, offered_by=self.actor
        )

    def test_extra_has_no_absence_employee_or_symbol_and_is_audited(self):
        slot = self.create()
        row = self.conn.execute(
            """
            SELECT s.absence_id, s.employee_number, s.job_symbol, s.craft, s.shift,
                   e.requested_by, e.reason, e.created_by
            FROM overtime.coverage_slots s
            JOIN overtime.extra_staffing_requests e ON e.id=s.extra_request_id
            WHERE s.id=%s
            """, (slot,),
        ).fetchone()
        self.assertEqual(row, (
            None, None, None, self.craft, "2-10PM",
            "Shift manager", "Special inspection", self.actor,
        ))
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM overtime.audit_log WHERE actor=%s "
            "AND event='extra_staffing_requested'", (self.actor,)
        ).fetchone())

    def test_manual_offer_accept_withdraw_and_no_show_use_normal_hours(self):
        slot = self.create()
        self.assertEqual(
            [c["employee_number"] for c in eligible_candidates(self.url, slot)],
            [self.candidate],
        )
        offer = self.offer(slot)
        self.assertEqual(self.status(slot), "offered")
        notice = self.conn.execute(
            "SELECT message FROM overtime.coverage_notifications "
            "WHERE username=%s ORDER BY id DESC LIMIT 1", (self.account,)
        ).fetchone()[0]
        self.assertIn("Extra staffing", notice)
        self.assertIn("Special inspection", notice)
        respond_to_offer(self.url, offer_id=offer, employee_number=self.candidate, accept=True)
        self.assertEqual(self.status(slot), "covered")
        withdraw_accepted_offer(self.url, offer_id=offer, employee_number=self.candidate)
        self.assertEqual(self.status(slot), "blanked")
        second = self.offer(slot)
        respond_to_offer(self.url, offer_id=second, employee_number=self.candidate, accept=True)
        end_coverage_offer(self.url, offer_id=second, changed_by=self.actor, outcome="no_show")
        self.assertEqual(self.status(slot), "blanked")
        self.assertEqual(self.conn.execute(
            "SELECT SUM(hours) FROM overtime.coverage_overtime_ledger WHERE employee_number=%s",
            (self.candidate,),
        ).fetchone()[0], 16)

    def test_decline_records_hours_and_reopens_extra(self):
        slot = self.create()
        offer = self.offer(slot)
        respond_to_offer(self.url, offer_id=offer, employee_number=self.candidate, accept=False)
        self.assertEqual(self.status(slot), "blanked")
        self.assertEqual(self.conn.execute(
            "SELECT hours, outcome FROM overtime.coverage_overtime_ledger WHERE offer_id=%s",
            (offer,),
        ).fetchone(), (8, "declined"))

    def test_automatic_fallback_includes_extra_and_advances_after_decline(self):
        slot = self.create()
        second_employee = self.candidate + "-second"
        self.conn.execute(
            """
            INSERT INTO overtime.users
                (employee_number, name, craft, shift, job_symbol)
            SELECT %s, 'Second extra candidate', craft, shift, job_symbol
            FROM overtime.users WHERE employee_number=%s
            """, (second_employee, self.candidate),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.user_accounts
                (username, password_hash, role, employee_number)
            VALUES (%s, 'test', 'user', %s)
            """, (self.account + "-second", second_employee),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.requests
                (employee_number, request_type, request_date, shift, craft,
                 availability_day, repeats_weekly, notification_method)
            SELECT %s, request_type, request_date, shift, craft,
                   availability_day, repeats_weekly, notification_method
            FROM overtime.requests WHERE employee_number=%s
            """, (second_employee, self.candidate),
        )
        self.conn.execute(
            """
            UPDATE overtime.coverage_config
            SET automatic_fallback_enabled=TRUE, admin_timeout_minutes=60,
                automatic_fallback_enabled_at=CURRENT_TIMESTAMP - INTERVAL '2 hours'
            WHERE config_id=1
            """
        )
        self.conn.execute(
            "UPDATE overtime.coverage_slots SET updated_at=CURRENT_TIMESTAMP - INTERVAL '2 hours' "
            "WHERE id=%s", (slot,),
        )
        connection = self.conn

        class ScopedCursor:
            def __init__(self):
                self.cursor = connection.cursor()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.cursor.close()

            def execute(self, query, params=()):
                # Limit the worker pass to the uncommitted fixture, never real jobs.
                if "SELECT s.id" in query and "CROSS JOIN overtime.coverage_config" in query:
                    query = query.replace(
                        "WHERE s.status='blanked'",
                        f"WHERE s.id={int(slot)} AND s.status='blanked'",
                    )
                self.cursor.execute(query, params)
                return self

            def __getattr__(self, name):
                return getattr(self.cursor, name)

        class ScopedConnection:
            def cursor(self):
                return ScopedCursor()

        with patch(
            "coverage_workflow.psycopg.connect",
            side_effect=lambda url: nullcontext(ScopedConnection()),
        ):
            self.assertEqual(automatic_fallback_pass(self.url), 1)
            first_offer, first_employee = self.conn.execute(
                "SELECT id, employee_number FROM overtime.coverage_offers "
                "WHERE slot_id=%s ORDER BY id DESC LIMIT 1", (slot,),
            ).fetchone()
            respond_to_offer(
                self.url, offer_id=first_offer, employee_number=first_employee, accept=False
            )
            self.assertEqual(automatic_fallback_pass(self.url), 1)
            next_employee = self.conn.execute(
                "SELECT employee_number FROM overtime.coverage_offers "
                "WHERE slot_id=%s AND status='offered'", (slot,),
            ).fetchone()[0]
            self.assertNotEqual(first_employee, next_employee)

    def test_extra_is_visible_in_admin_offers_claimed_and_history_queries(self):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        functions = {
            node.name: node for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef)
        }

        def find_query(function, marker):
            return next(
                node.args[0].value
                for node in ast.walk(functions[function])
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "db_query" and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and marker in node.args[0].value
            )

        slot = self.create()
        offer = self.offer(slot)
        admin_query = find_query("render_coverage_admin_panel", 's.id AS "Slot"')
        admin_rows = self.conn.execute(
            admin_query, (True, self.work_date, self.work_date, True, [self.craft])
        ).fetchall()
        self.assertIn(slot, [row[0] for row in admin_rows])
        offers_query = find_query("render_coverage_responses", "ca.reason AS \"Reason\"")
        offers = self.conn.execute(offers_query, (self.candidate,)).fetchall()
        self.assertIn(offer, [row[0] for row in offers])
        respond_to_offer(self.url, offer_id=offer, employee_number=self.candidate, accept=True)
        accepted_query = find_query(
            "render_coverage_responses", 'target.name AS "Covering for", extra.reason'
        )
        self.assertIn(
            offer,
            [row[0] for row in self.conn.execute(accepted_query, (self.candidate,)).fetchall()],
        )
        history_query = find_query("render_my_overtime_history", 'AS "Extra reason"')
        self.assertEqual(
            len(self.conn.execute(history_query, (self.candidate,)).fetchall()), 1
        )
        report_query = find_query("render_overtime_balance_report", 'AS "Extra reason"')
        report = self.conn.execute(report_query, (False, [self.craft])).fetchall()
        self.assertEqual(len(report), 1)

    def test_craft_availability_and_absence_filters_still_apply(self):
        slot = self.create()
        for column, value in (("craft", self.other_craft), ("shift", "2-10PM")):
            with self.conn.transaction(force_rollback=True):
                if column == "craft":
                    self.conn.execute(
                        "UPDATE overtime.users SET craft=%s WHERE employee_number=%s",
                        (value, self.candidate),
                    )
                else:
                    self.conn.execute(
                        "UPDATE overtime.users SET shift=%s WHERE employee_number=%s",
                        (value, self.candidate),
                    )
                    self.conn.execute(
                        "UPDATE overtime.users SET job_symbol=%s WHERE employee_number=%s",
                        (
                            "GMV-00-MT" if self.work_date.weekday() >= 5 else "GMV-00-SS",
                            self.candidate,
                        ),
                    )
                self.assertEqual(eligible_candidates(self.url, slot), [])
        with self.conn.transaction(force_rollback=True):
            self.conn.execute(
                "DELETE FROM overtime.requests WHERE employee_number=%s", (self.candidate,)
            )
            self.assertEqual(eligible_candidates(self.url, slot), [])
        with self.conn.transaction(force_rollback=True):
            self.conn.execute(
                "INSERT INTO overtime.requests (employee_number, request_type, request_date) "
                "VALUES (%s, 'report_off', %s)", (self.candidate, self.work_date)
            )
            self.assertEqual(eligible_candidates(self.url, slot), [])

    def test_validation_and_admin_scope(self):
        for overrides in (
            {"requested_by": " "}, {"reason": ""}, {"craft": "Missing craft"},
            {"shift": "bad"}, {"work_date": date.today() - timedelta(days=1)},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.create(**overrides)
        self.conn.execute(
            "UPDATE overtime.user_accounts SET role='admin' WHERE username=%s", (self.actor,)
        )
        with self.assertRaises(PermissionError):
            self.create()
        self.conn.execute(
            "INSERT INTO overtime.craft_coordinators (craft_name, coordinator_username) "
            "VALUES (%s, %s)", (self.craft, self.actor)
        )
        self.assertIsInstance(self.create(), int)
        with self.assertRaises(PermissionError):
            self.create(craft=self.other_craft)
        self.conn.execute(
            "UPDATE overtime.user_accounts SET is_active=FALSE WHERE username=%s", (self.actor,)
        )
        with self.assertRaises(PermissionError):
            self.create()


UI_FIXTURE = """
from datetime import date
import pandas as pd
import psycopg
import streamlit as st
IS_SUPERUSER = st.session_state.get("supervisor", True)
IS_ADMIN = st.session_state.get("admin", False)
COVERAGE_CRAFTS = ["Electrician"]
CURRENT_USERNAME = "signed-in"
DATABASE_URL = "test-database"
def display_craft(value): return value
def db_query(sql, params):
    return pd.DataFrame({"craft_name": (
        ["Electrician", "Machinist"] if params[0] else COVERAGE_CRAFTS
    )})
def create_extra_staffing_request(url, **kwargs):
    st.session_state["submitted_extra"] = kwargs
    return 123
"""


class ExtraStaffingFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        function = next(
            node for node in ast.parse(cls.source).body
            if isinstance(node, ast.FunctionDef) and node.name == "render_extra_staffing_form"
        )
        cls.app_source = UI_FIXTURE + "\n" + ast.get_source_segment(
            cls.source, function
        ) + "\nrender_extra_staffing_form()\n"

    def test_form_requires_details_and_creates_craft_date_shift_request(self):
        app = AppTest.from_string(self.app_source).run()
        self.assertEqual(app.expander[0].label, "Bring in an Extra Employee")
        app.button[0].click().run()
        self.assertIn("who is requesting", app.error[0].value)
        app.text_input(key="extra_requested_by").set_value("Foreman")
        app.text_area(key="extra_reason").set_value("Inspection")
        app.selectbox(key="extra_craft").select("Electrician")
        app.selectbox(key="extra_shift").select("2-10PM")
        app.button[0].click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.session_state["submitted_extra"], dict(
            created_by="signed-in", requested_by="Foreman", reason="Inspection",
            craft="Electrician", work_date=date.today(), shift="2-10PM",
        ))
        self.assertIn("Make a request to cover a job", self.source)
        self.assertNotIn("Employee not listed above? Request coverage manually", self.source)

    def test_admin_crafts_and_user_access(self):
        app = AppTest.from_string(self.app_source)
        app.session_state["supervisor"] = False
        app.session_state["admin"] = True
        app.run()
        self.assertEqual(app.selectbox(key="extra_craft").options, ["Electrician"])
        app.session_state["admin"] = False
        app.run()
        self.assertEqual(len(app.expander), 0)


if __name__ == "__main__":
    unittest.main()
