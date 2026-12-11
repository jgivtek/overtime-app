import ast
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

import rules_reference
from streamlit.testing.v1 import AppTest


class RulesReferenceTests(unittest.TestCase):
    def test_reference_contains_only_implemented_sections(self):
        self.assertTrue(rules_reference.RULES_SECTIONS)
        for title, status, rules in rules_reference.RULES_SECTIONS:
            with self.subTest(section=title):
                self.assertEqual(status, "IMPLEMENTED")
                self.assertTrue(rules)
        text = " ".join(
            rule
            for _, _, rules in rules_reference.RULES_SECTIONS
            for rule in rules
        ).lower()
        for proposal in (
            "moratorium", "severe-weather", "declared emergency",
            "7-day block", "7 days", "every sunday at 6",
            "pre-shift", "800000", "four-hour", "two-factor",
            "not yet", "pending discussion", "to implement",
        ):
            with self.subTest(excluded=proposal):
                self.assertNotIn(proposal, text)

    def test_directions_cover_both_employee_and_management_tasks(self):
        sections = rules_reference.USER_DIRECTIONS_SECTIONS
        self.assertTrue(all(status == "IMPLEMENTED" and steps for _, status, steps in sections))
        titles = [title for title, _, _ in sections]
        self.assertIn("Employee: report time off", titles)
        self.assertIn("Employee: say when you can work overtime", titles)
        self.assertIn("Employee: answer an overtime offer", titles)
        self.assertIn("Supervisor: handle call-offs", titles)
        self.assertIn("Supervisor: acknowledge availability", titles)
        self.assertIn("Admin or Supervisor: send offers and track coverage", titles)
        html = rules_reference.build_user_directions_html()
        self.assertIn("<h1>User Directions</h1>", html)
        self.assertEqual(html.count("<ol>"), len(sections))
        self.assertIn("does not process existing pending submissions or report-offs", html)
        self.assertIn("The job is filled only after they accept.", html)
        for title, _, steps in sections:
            self.assertIn(f"<h2>{escape(title)}</h2>", html)
            for step in steps:
                self.assertIn(f"<li>{escape(step)}</li>", html)
        self.assertNotIn("Moratorium", html)
        self.assertNotIn("PARTIALLY IMPLEMENTED", html)

    def test_current_workflow_is_documented(self):
        html = rules_reference.build_rules_html()
        for label in (
            "Employee availability & report-offs",
            "Call-offs & time off - coverage needed",
            "Overtime availability - willing to work",
            "Mark all availability as reviewed",
            "Send overtime offers - action required",
            "Open jobs - send overtime offers",
            "Send overtime offer",
            "Save calendar PDF",
        ):
            with self.subTest(label=label):
                self.assertIn(escape(label), html)
        self.assertIn("Creating an opening does not send an offer.", html)
        self.assertIn("does not process existing pending submissions or report-offs", html)
        self.assertIn("job is filled only when an employee accepts", html)

    def test_html_contains_every_current_rule_and_no_future_sections(self):
        html = rules_reference.build_rules_html()
        self.assertIn("window.print()", html)
        self.assertIn("implemented application behavior", html)
        self.assertIn("Email delivery requires configured SMTP.", html)
        for title, status, rules in rules_reference.RULES_SECTIONS:
            self.assertIn(f"<h2>{escape(title)}</h2>", html)
            for rule in rules:
                self.assertIn(f"<li>{escape(rule)}</li>", html)
        for obsolete in ("PARTIALLY IMPLEMENTED", "NOT YET DECIDED", "Open decisions to verify"):
            self.assertNotIn(obsolete, html)

    def test_pdf_renders_all_current_rules(self):
        with patch("rules_reference.Paragraph", wraps=rules_reference.Paragraph) as paragraph:
            pdf = rules_reference.build_rules_pdf()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        paragraphs = [call.args[0] for call in paragraph.call_args_list]
        for title, status, rules in rules_reference.RULES_SECTIONS:
            self.assertIn(escape(title), paragraphs)
            for rule in rules:
                self.assertIn(escape(rule), paragraphs)
        self.assertTrue(any("implemented application" in text for text in paragraphs))
        self.assertFalse(any("partially implemented" in text for text in paragraphs))

    def test_directions_pdf_has_its_own_title_and_numbered_steps(self):
        with (
            patch("rules_reference.Paragraph", wraps=rules_reference.Paragraph) as paragraph,
            patch("rules_reference.ListFlowable", wraps=rules_reference.ListFlowable) as steps,
        ):
            pdf = rules_reference.build_user_directions_pdf()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        paragraphs = [call.args[0] for call in paragraph.call_args_list]
        self.assertIn("User Directions", paragraphs)
        for title, _, directions in rules_reference.USER_DIRECTIONS_SECTIONS:
            self.assertIn(escape(title), paragraphs)
            for direction in directions:
                self.assertIn(escape(direction), paragraphs)
        self.assertTrue(all(call.kwargs["bulletType"] == "1" for call in steps.call_args_list))

    def test_button_guide_orders_roles_and_explains_workflows(self):
        sections = rules_reference.BUTTON_WORKFLOW_SECTIONS
        roles = [int(title[0]) for title, _, _ in sections]
        self.assertEqual(roles, sorted(roles))
        self.assertEqual(set(roles), {1, 2, 3})
        for title, status, controls in sections:
            with self.subTest(section=title):
                self.assertEqual(status, "IMPLEMENTED")
                self.assertTrue(any("Workflow" in control for control in controls))
        text = " ".join(control for _, _, controls in sections for control in controls)
        for distinction in (
            "Submission does not guarantee paid leave",
            "does not send an overtime offer",
            "An unanswered offer is not coverage",
            "Availability is already usable",
            "Accepted hours remain counted",
            "employee-review page, People & Access, and System are Supervisor-only",
            "Admin assigned to Foremen",
            "Employee configuration still uses the Admin's assigned crafts",
        ):
            with self.subTest(distinction=distinction):
                self.assertIn(distinction.lower(), text.lower())

    def test_button_guide_covers_current_action_buttons(self):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        text = " ".join(
            control for _, _, controls in rules_reference.BUTTON_WORKFLOW_SECTIONS
            for control in controls
        )
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("button", "form_submit_button", "download_button")
                and node.args
            ):
                label = node.args[0]
                if isinstance(label, ast.Constant) and isinstance(label.value, str):
                    with self.subTest(button=label.value):
                        self.assertIn(label.value, text)
        for label in ("Find coverage", "Mark as reviewed", "Mark all availability as reviewed",
                      "Delete selected job symbol(s)"):
            self.assertIn(label, text)

    def test_button_guide_renders_every_section_in_html_and_pdf(self):
        html = rules_reference.build_button_workflows_html()
        self.assertIn("<h1>Buttons &amp; Workflows by Role</h1>", html)
        self.assertIn("window.print()", html)
        with patch("rules_reference.Paragraph", wraps=rules_reference.Paragraph) as paragraph:
            pdf = rules_reference.build_button_workflows_pdf()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        paragraphs = [call.args[0] for call in paragraph.call_args_list]
        self.assertIn("Buttons &amp; Workflows by Role", paragraphs)
        for title, _, controls in rules_reference.BUTTON_WORKFLOW_SECTIONS:
            self.assertIn(f"<h2>{escape(title)}</h2>", html)
            self.assertIn(escape(title), paragraphs)
            for control in controls:
                self.assertIn(f"<li>{escape(control)}</li>", html)
                self.assertIn(escape(control), paragraphs)


class RulesReferencePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        branch = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == (
                "IS_SUPERUSER and selected_admin_section == 'Rules reference'"
            )
        )
        cls.source = (
            "import streamlit as st\n"
            "from rules_reference import (build_rules_html, build_rules_pdf, "
            "build_user_directions_html, build_user_directions_pdf, "
            "build_button_workflows_html, build_button_workflows_pdf)\n"
            "IS_SUPERUSER = True\nselected_admin_section = 'Rules reference'\n"
            + ast.unparse(branch)
        )

    def test_document_selector_switches_between_separate_downloads_and_views(self):
        app = AppTest.from_string(self.source).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(
            app.segmented_control[0].options,
            ["Overtime Portal Rules", "User Directions", "Buttons & Workflows by Role"]
        )
        self.assertEqual(len(app.get("iframe")), 1)
        self.assertEqual(
            app.get("download_button")[0].label, "Download Overtime Portal Rules (PDF)"
        )
        app.segmented_control[0].set_value("User Directions").run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(len(app.get("iframe")), 1)
        self.assertEqual(
            app.get("download_button")[0].label, "Download User Directions (PDF)"
        )
        app.segmented_control[0].set_value("Buttons & Workflows by Role").run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(len(app.get("iframe")), 1)
        self.assertEqual(
            app.get("download_button")[0].label, "Download Buttons & Workflows by Role (PDF)"
        )
        app.segmented_control[0].set_value("Overtime Portal Rules").run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(
            app.get("download_button")[0].label, "Download Overtime Portal Rules (PDF)"
        )

if __name__ == "__main__":
    unittest.main()
