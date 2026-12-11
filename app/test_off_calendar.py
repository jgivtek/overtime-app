import ast
import unittest
from pathlib import Path

from off_calendar import build_calendar_html, build_calendar_pdf, month_weeks
from streamlit.testing.v1 import AppTest


FIXTURE = """
import calendar
from datetime import date
import pandas as pd
import streamlit as st
from off_calendar import WEEKDAYS, build_calendar_pdf, entries_by_day, month_weeks

IS_SUPERUSER = st.session_state.get("supervisor", True)
COVERAGE_CRAFTS = ["Electrician"]

def display_craft(value):
    return value

def db_query(sql, params=()):
    if "SELECT craft_name" in sql:
        return pd.DataFrame({"craft_name": ["Electrician", "Machinist"]})
    first, last, crafts = params
    st.session_state["queried_crafts"] = crafts
    columns = [
        "name", "craft", "request_date", "reason",
        "shift", "slot_status", "cover_name",
    ]
    rows = [
        ("Alice Example", "Electrician", date(2026, 11, 2),
         "Vacation Day", "2-10PM", "covered", "Chris Cover"),
        ("Bob Example", "Machinist", date(2026, 11, 2),
         "Sick Day", "6-2PM", "offered", None),
        ("Dana Example", "Electrician", date(2026, 11, 3),
         "Personal Day", "2-10PM", "blanked", None),
    ]
    return pd.DataFrame(
        [r for r in rows if first <= r[2] <= last and r[1] in crafts],
        columns=columns,
    )
"""


class OffCalendarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).with_name("main.py").read_text(encoding="utf-8-sig")
        function = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef) and node.name == "render_off_calendar"
        )
        cls.app_source = (
            FIXTURE + "\n" + ast.get_source_segment(source, function).replace(
                "date.today()", "date(2026, 11, 2)"
            )
            + "\nrender_off_calendar()\n"
        )

    def make_app(self, supervisor=True):
        app = AppTest.from_string(self.app_source)
        app.session_state["supervisor"] = supervisor
        app.run()
        self.assertEqual(len(app.exception), 0)
        return app

    def test_calendar_has_weekdays_and_full_daily_details(self):
        app = self.make_app()
        self.assertEqual(len(app.multiselect), 0)
        self.assertEqual(app.pills[0].value, ["Electrician", "Machinist"])
        self.assertEqual(len([b for b in app.button if b.key.startswith("off_calendar_day_")]), 30)
        self.assertEqual(app.button(key="off_calendar_day_2026-11-02").label, "Mon 2")
        headings = [m.value for m in app.markdown]
        self.assertIn("**Sunday**", headings)
        self.assertIn("**Saturday**", headings)
        grid = next(
            container for container in app.get("container")
            if container.key == "off_calendar_grid"
        )
        self.assertIn("**Sunday**", [m.value for m in grid.markdown])
        self.assertEqual(len(grid.button), 30)
        self.assertEqual(app.subheader[-1].value, "Monday, November 02, 2026")
        self.assertIn("**Alice Example**", headings)
        self.assertIn("Covered by Chris Cover", [s.value for s in app.success])
        self.assertIn(
            "Awaiting a response to a coverage offer.", [w.value for w in app.warning]
        )

    def test_select_day_and_empty_day_preserves_month_overview(self):
        app = self.make_app()
        app.button(key="off_calendar_day_2026-11-03").click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.subheader[-1].value, "Tuesday, November 03, 2026")
        self.assertIn("**Dana Example**", [m.value for m in app.markdown])
        self.assertNotIn("**Alice Example**", [m.value for m in app.markdown])
        app.button(key="off_calendar_day_2026-11-04").click().run()
        self.assertIn(
            "No absences for the selected date and crafts.", [i.value for i in app.info]
        )
        self.assertEqual(len(app.button), 31)

    def test_multi_craft_filter_all_and_empty_selection(self):
        app = self.make_app()
        app.pills[0].set_value(["Machinist"]).run()
        self.assertEqual(app.session_state["queried_crafts"], ["Machinist"])
        self.assertNotIn("**Alice Example**", [m.value for m in app.markdown])
        app.button(key="off_calendar_all_crafts").click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.session_state["queried_crafts"], ["Electrician", "Machinist"])
        app.pills[0].set_value([]).run()
        self.assertIn("Choose at least one craft.", [i.value for i in app.info])

    def test_month_change_resets_selected_day_and_handles_empty_month(self):
        app = self.make_app()
        app.selectbox[0].select((2026, 12)).run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.subheader[-1].value, "Tuesday, December 01, 2026")
        self.assertEqual(len(app.button), 32)
        self.assertIn(
            "No absences for the selected date and crafts.", [i.value for i in app.info]
        )

    def test_admin_crafts_remain_scoped(self):
        app = self.make_app(supervisor=False)
        self.assertEqual(app.pills[0].value, ["Electrician"])
        app.button(key="off_calendar_all_crafts").click().run()
        self.assertEqual(app.session_state["queried_crafts"], ["Electrician"])

    def test_export_weekdays_and_month_alignment(self):
        self.assertEqual(month_weeks(2026, 11)[0], [1, 2, 3, 4, 5, 6, 7])
        html = build_calendar_html(2026, 11, [])
        self.assertIn("<b>Mon 2</b>", html)
        self.assertIn("<b>Sun 1</b>", html)
        self.assertTrue(build_calendar_pdf(2026, 11, []).startswith(b"%PDF"))

    def test_pdf_download_does_not_navigate_or_rerun_the_app(self):
        app = self.make_app()
        download = app.get("download_button")[0]
        self.assertEqual(download.proto.label, "Save calendar PDF")
        self.assertTrue(download.proto.ignore_rerun)
        self.assertEqual(download.proto.url.split("?")[0][-4:], ".bin")
        self.assertTrue(
            any("normal email app" in caption.value for caption in app.caption)
        )


if __name__ == "__main__":
    unittest.main()
