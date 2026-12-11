import ast
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest


class ReportOffNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        branch = next(
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == "selected_user_section == 'Report off work'"
        )
        form = next(node for node in branch.body if isinstance(node, ast.With))
        submit = next(
            node for node in form.body
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Call)
            and ast.unparse(node.test.func) == "st.form_submit_button"
        )
        submit.body = [ast.Pass()]
        submit.orelse = []
        form.body = form.body[:form.body.index(submit) + 1]
        branch.body = branch.body[:branch.body.index(form) + 1]
        cls.source = (
            "from datetime import date\nimport streamlit as st\n"
            "selected_user_section = 'Report off work'\n" + ast.unparse(branch)
        )

    def test_notice_tracks_every_leave_type_above_submit(self):
        app = AppTest.from_string(self.source).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(
            app.info[0].value,
            "Your time off request will be reported. "
            "Management will review and determine any applicable pay.",
        )
        for reason in app.selectbox[0].options:
            with self.subTest(reason=reason):
                app.selectbox[0].select(reason).run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual(
                    app.info[0].value,
                    f"Your {reason} request will be reported. "
                    "Management will review and determine any applicable pay.",
                )
                form = app.get("form")[0]
                elements = list(form)
                self.assertLess(
                    elements.index(app.info[0]), elements.index(app.button[0])
                )


if __name__ == "__main__":
    unittest.main()
