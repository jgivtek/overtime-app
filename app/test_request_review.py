import ast
import json
import os
import unittest
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg

from coverage_workflow import (
    create_gf_absence, review_employee_request, review_availability_requests,
    set_availability_auto_review,
)


@unittest.skipUnless(os.environ.get("DATABASE_URL"), "Requires PostgreSQL DATABASE_URL")
class RequestReviewTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["DATABASE_URL"]
        self.conn = psycopg.connect(self.url)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.conn.execute(
            "UPDATE overtime.coverage_config SET availability_auto_review=FALSE WHERE config_id=1"
        )
        token = uuid4().hex
        self.actor = f"review-supervisor-{token}"
        self.employee = f"review-employee-{token}"
        self.conn.execute(
            """
            INSERT INTO overtime.user_accounts (username, password_hash, role)
            VALUES (%s, 'test-not-a-password', 'superuser')
            """,
            (self.actor,),
        )
        self.conn.execute(
            """
            INSERT INTO overtime.users
                (employee_number, name, craft, shift, job_symbol)
            VALUES (%s, 'Request review test', 'Electrician', '6-2PM', 'GMV-00-SS')
            """,
            (self.employee,),
        )

    def request(self, kind="report_off", work_date=date(2026, 11, 2)):
        return self.conn.execute(
            """
            INSERT INTO overtime.requests
                (employee_number, request_type, request_date, reason)
            VALUES (%s, %s, %s, 'Personal Day') RETURNING id
            """,
            (self.employee, kind, work_date),
        ).fetchone()[0]

    def review(self, request_id, **kwargs):
        with patch("coverage_workflow.psycopg.connect", return_value=nullcontext(self.conn)):
            return review_employee_request(
                self.url, request_id=request_id, reviewed_by=self.actor, **kwargs
            )

    def bulk_review(self, **kwargs):
        with patch("coverage_workflow.psycopg.connect", return_value=nullcontext(self.conn)):
            return review_availability_requests(
                self.url, reviewed_by=self.actor, **kwargs
            )

    def automatic_review(self, enabled):
        with patch("coverage_workflow.psycopg.connect", return_value=nullcontext(self.conn)):
            set_availability_auto_review(self.url, enabled=enabled, changed_by=self.actor)

    def slot_count(self):
        return self.conn.execute(
            "SELECT count(*) FROM overtime.coverage_slots WHERE employee_number=%s",
            (self.employee,),
        ).fetchone()[0]

    def test_absence_creates_scheduled_job_and_records_request(self):
        request_id = self.request()
        self.assertIn("Find Coverage", self.review(request_id))
        self.assertEqual(self.slot_count(), 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT status, reviewed_by FROM overtime.requests WHERE id=%s",
                (request_id,),
            ).fetchone(),
            ("approved", self.actor),
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT shift FROM overtime.coverage_slots WHERE employee_number=%s",
                (self.employee,),
            ).fetchone()[0], "6-2PM"
        )
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            self.review(request_id)
        self.assertEqual(self.slot_count(), 1)

    def test_duplicate_report_reuses_existing_absence_and_job(self):
        self.review(self.request())
        self.conn.execute(
            "UPDATE overtime.coverage_slots SET status='covered' WHERE employee_number=%s",
            (self.employee,),
        )
        self.review(self.request())
        self.assertEqual(self.slot_count(), 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM overtime.coverage_slots WHERE employee_number=%s",
                (self.employee,),
            ).fetchone()[0], "covered"
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM overtime.coverage_absences WHERE employee_number=%s",
                (self.employee,),
            ).fetchone()[0], 1
        )

    def test_existing_manually_created_coverage_is_reused(self):
        with patch("coverage_workflow.psycopg.connect", return_value=nullcontext(self.conn)):
            create_gf_absence(
                self.url, employee_number=self.employee, created_by=self.actor,
                start_date=date(2026, 11, 2), end_date=date(2026, 11, 4),
                reason="Personal Day", admin_note="Manual test",
            )
        self.review(self.request())
        self.assertEqual(self.slot_count(), 3)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM overtime.coverage_absences WHERE employee_number=%s",
                (self.employee,),
            ).fetchone()[0], 1
        )

    def test_split_shift_is_used_and_day_off_has_no_job(self):
        self.conn.execute(
            "INSERT INTO overtime.employee_shift_overrides VALUES (%s, 'Monday', '2-10PM')",
            (self.employee,),
        )
        self.review(self.request())
        self.assertEqual(
            self.conn.execute(
                "SELECT shift FROM overtime.coverage_slots WHERE employee_number=%s",
                (self.employee,),
            ).fetchone()[0], "2-10PM"
        )
        self.assertIn("scheduled day off", self.review(self.request(work_date=date(2026, 11, 1))))
        self.assertEqual(self.slot_count(), 1)

    def test_availability_does_not_create_coverage(self):
        self.assertEqual(
            self.review(self.request("overtime")),
            "Overtime availability marked as reviewed.",
        )
        self.assertEqual(self.slot_count(), 0)

    def test_bulk_review_filters_dates_and_preserves_absences_and_audit(self):
        self.prepare_bulk_craft()
        report = self.request()
        availability = self.request("overtime")
        later = self.request("overtime", work_date=date(2026, 11, 3))
        self.assertEqual(
            self.bulk_review(start_date=date(2026, 11, 2), end_date=date(2026, 11, 2)), 1
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT id, status FROM overtime.requests WHERE id=ANY(%s) ORDER BY id",
                ([report, availability, later],),
            ).fetchall(),
            [(report, "pending"), (availability, "approved"), (later, "pending")],
        )
        self.assertEqual(self.bulk_review(), 1)
        self.assertEqual(self.bulk_review(), 0)
        self.assertEqual(self.slot_count(), 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM overtime.audit_log "
                "WHERE actor=%s AND event='availability_bulk_reviewed'", (self.actor,),
            ).fetchone()[0], 2,
        )
        for start, end in ((date(2026, 11, 3), date(2026, 11, 2)), (date(2026, 11, 2), None)):
            with self.assertRaises(ValueError):
                self.bulk_review(start_date=start, end_date=end)

    def test_bulk_review_enforces_active_role_and_admin_craft_scope(self):
        craft = self.prepare_bulk_craft(assign=False)
        self.request("overtime")
        self.conn.execute(
            "UPDATE overtime.user_accounts SET role='admin' WHERE username=%s", (self.actor,)
        )
        self.assertEqual(self.bulk_review(), 0)
        self.conn.execute(
            "INSERT INTO overtime.craft_coordinators (craft_name, coordinator_username) "
            "VALUES (%s, %s)", (craft, self.actor),
        )
        self.assertEqual(self.bulk_review(), 1)
        self.assertEqual(self.slot_count(), 0)
        self.conn.execute(
            "UPDATE overtime.user_accounts SET is_active=FALSE WHERE username=%s", (self.actor,)
        )
        with self.assertRaises(PermissionError):
            self.bulk_review()
        self.conn.execute(
            "UPDATE overtime.user_accounts SET role='user', is_active=TRUE WHERE username=%s",
            (self.actor,),
        )
        with self.assertRaises(PermissionError):
            self.bulk_review()

    def test_individual_availability_review_respects_admin_craft_scope(self):
        craft = self.prepare_bulk_craft(assign=False)
        request_id = self.request("overtime")
        with self.assertRaises(PermissionError):
            self.review(request_id)
        self.conn.execute(
            "INSERT INTO overtime.craft_coordinators (craft_name, coordinator_username) "
            "VALUES (%s, %s)", (craft, self.actor),
        )
        self.assertIn("marked as reviewed", self.review(request_id))
        with self.assertRaises(PermissionError):
            self.review(self.request())

    def test_bulk_review_is_atomic_if_auditing_fails(self):
        self.prepare_bulk_craft()
        request_id = self.request("overtime")
        with self.conn.transaction(force_rollback=True):
            with patch("coverage_workflow.json.dumps", side_effect=ValueError("test audit failure")):
                with self.assertRaisesRegex(ValueError, "audit failure"):
                    self.bulk_review()
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM overtime.requests WHERE id=%s", (request_id,),
            ).fetchone()[0], "pending",
        )

    def prepare_bulk_craft(self, assign=True):
        craft = f"Review test craft {uuid4().hex}"
        self.conn.execute(
            "INSERT INTO overtime.crafts (craft_name, prefix) VALUES (%s, 'ZZR')", (craft,)
        )
        self.conn.execute(
            "UPDATE overtime.users SET craft=%s WHERE employee_number=%s",
            (craft, self.employee),
        )
        self.conn.execute(
            "UPDATE overtime.user_accounts SET role='admin' WHERE username=%s", (self.actor,)
        )
        if assign:
            self.conn.execute(
                "INSERT INTO overtime.craft_coordinators (craft_name, coordinator_username) "
                "VALUES (%s, %s)", (craft, self.actor),
            )
        return craft

    def test_automatic_review_only_handles_new_availability_and_can_be_disabled(self):
        existing = self.request("overtime")
        self.automatic_review(True)
        availability = self.request("overtime")
        report = self.request()
        self.assertEqual(
            self.conn.execute(
                "SELECT id, status FROM overtime.requests WHERE id=ANY(%s) ORDER BY id",
                ([existing, availability, report],),
            ).fetchall(),
            [(existing, "pending"), (availability, "approved"), (report, "pending")],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT reviewed_by, reviewed_at IS NOT NULL "
                "FROM overtime.requests WHERE id=%s", (availability,),
            ).fetchone(), (self.actor, True),
        )
        detail = self.conn.execute(
            "SELECT detail FROM overtime.audit_log WHERE actor=%s "
            "AND event='availability_auto_reviewed'", (self.actor,),
        ).fetchone()[0]
        self.assertEqual(json.loads(detail), {"request_id": availability, "automatic": True})
        self.automatic_review(False)
        pending = self.request("overtime")
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM overtime.requests WHERE id=%s", (pending,)
            ).fetchone()[0], "pending",
        )
        self.assertEqual(self.slot_count(), 0)

    def test_history_identifies_automatic_review_and_filters_dates(self):
        self.automatic_review(True)
        availability = self.request("overtime")
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        query = next(
            node.args[0].value for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "db_query" and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and 'AS "Review method"' in node.args[0].value
        )
        cursor = self.conn.execute(
            query, (date(2026, 11, 2), date(2026, 11, 2), True, self.actor),
        )
        columns = [column.name for column in cursor.description]
        row = next(dict(zip(columns, values)) for values in cursor.fetchall() if values[0] == availability)
        self.assertEqual(row["Status"], "Reviewed")
        self.assertEqual(row["Review method"], "Automatic")
        self.assertNotIn(
            availability,
            [row[0] for row in self.conn.execute(
                query, (date(2026, 11, 3), date(2026, 11, 3), True, self.actor),
            ).fetchall()],
        )

    def test_automatic_review_setting_requires_active_supervisor(self):
        for role, active in (("admin", True), ("user", True), ("superuser", False)):
            self.conn.execute(
                "UPDATE overtime.user_accounts SET role=%s, is_active=%s WHERE username=%s",
                (role, active, self.actor),
            )
            with self.assertRaises(PermissionError):
                self.automatic_review(True)
    def test_dismissal_requires_reason_and_audits_it(self):
        request_id = self.request()
        with self.assertRaisesRegex(ValueError, "reason"):
            self.review(request_id, dismiss_reason=" ")
        self.assertIn("dismissed", self.review(request_id, dismiss_reason="Entered wrong date"))
        detail = self.conn.execute(
            "SELECT detail FROM overtime.audit_log "
            "WHERE actor=%s AND event='request_dismissed'",
            (self.actor,),
        ).fetchone()[0]
        self.assertEqual(
            json.loads(detail), {"request_id": request_id, "reason": "Entered wrong date"}
        )
        self.assertEqual(
            self.conn.execute(
                """
                SELECT detail::jsonb->>'reason' FROM overtime.audit_log
                WHERE event='request_dismissed'
                  AND detail::jsonb->>'request_id'=%s
                """,
                (str(request_id),),
            ).fetchone()[0], "Entered wrong date"
        )
        self.assertEqual(self.slot_count(), 0)

    def test_active_coverage_is_not_orphaned_by_dismissal(self):
        self.review(self.request())
        duplicate = self.request()
        with self.assertRaisesRegex(ValueError, "active coverage"):
            self.review(duplicate, dismiss_reason="Mistake")
        self.assertEqual(self.slot_count(), 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM overtime.requests WHERE id=%s", (duplicate,)
            ).fetchone()[0], "pending"
        )

    def test_only_active_supervisor_can_process(self):
        request_id = self.request()
        for role, active in (("admin", True), ("user", True), ("superuser", False)):
            self.conn.execute(
                "UPDATE overtime.user_accounts SET role=%s, is_active=%s WHERE username=%s",
                (role, active, self.actor),
            )
            with self.assertRaises(PermissionError):
                self.review(request_id)
        self.assertEqual(self.slot_count(), 0)

    def test_failure_rolls_back_coverage_and_leaves_request_pending(self):
        request_id = self.request()
        with self.conn.transaction(force_rollback=True):
            with patch("coverage_workflow.notify_craft_admins", side_effect=ValueError("test failure")):
                with self.assertRaisesRegex(ValueError, "test failure"):
                    self.review(request_id)
        self.assertEqual(self.slot_count(), 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT status FROM overtime.requests WHERE id=%s", (request_id,)
            ).fetchone()[0], "pending"
        )


if __name__ == "__main__":
    unittest.main()
