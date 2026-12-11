import calendar
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def short_name(full_name):
    parts = str(full_name or "").split()
    if not parts:
        return "Unknown"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def short_reason(reason):
    text = str(reason or "").strip()
    return {"Vacation Week": "Vacation"}.get(text, text or "Off")


def month_weeks(year, month):
    return calendar.Calendar(firstweekday=6).monthdayscalendar(year, month)


def entries_by_day(rows):
    by_day = {}
    for name, craft, request_date, reason, shift, slot_status, cover in rows:
        if cover:
            cover_text = f"Covered by {short_name(cover)}"
        elif slot_status:
            cover_text = "Not yet covered"
        else:
            cover_text = ""
        by_day.setdefault(request_date.day, []).append(
            (
                short_name(name),
                craft,
                short_reason(reason),
                str(shift or ""),
                cover_text,
                bool(cover),
            )
        )
    for day in by_day:
        by_day[day].sort()
    return by_day


def build_calendar_html(year, month, rows, title_suffix=""):
    by_day = entries_by_day(rows)
    title = f"{calendar.month_name[month]} {year} — Who is off{title_suffix}"
    head = "".join(f"<th>{day}</th>" for day in WEEKDAYS)
    body = []
    for week in month_weeks(year, month):
        cells = []
        for weekday, day in zip(WEEKDAYS, week):
            if day == 0:
                cells.append('<td class="empty"></td>')
                continue
            people = "".join(
                f"<div class='p {'filled' if filled else ''}'>"
                f"<b>{escape(name)}</b> · {escape(reason)}"
                f"<span>{escape(craft or '')} · {escape(shift)}</span>"
                + (f"<span class='c'>{escape(cover_text)}</span>" if cover_text else "")
                + "</div>"
                for name, craft, reason, shift, cover_text, filled in by_day.get(day, [])
            )
            cells.append(f"<td><b>{weekday} {day}</b>{people}</td>")
        body.append(f"<tr>{''.join(cells)}</tr>")
    return f"""
<style>
body{{font-family:Arial,sans-serif;margin:8px}}
h2{{margin:4px 0 8px}}
table{{border-collapse:collapse;width:100%;table-layout:fixed}}
th,td{{border:1px solid #888;vertical-align:top;padding:4px;font-size:13px}}
th{{background:#e6e6e6}}
td{{height:90px}}
td.empty{{background:#f3f3f3}}
.p{{margin-top:4px;line-height:1.2;padding:2px 3px;border-left:3px solid #c0392b;background:#fdf0ee}}
.p.filled{{border-left-color:#2e8b57;background:#eaf6ee}}
.p span{{display:block;color:#555;font-size:11px}}
.p span.c{{color:#222;font-weight:bold}}
button{{margin-bottom:8px;padding:6px 14px;font-size:14px}}
@media print{{button{{display:none}}}}
</style>
<button onclick="window.print()">Print this calendar</button>
<h2>{escape(title)}</h2>
<table><tr>{head}</tr>{''.join(body)}</table>
"""


def build_calendar_pdf(year, month, rows, title_suffix=""):
    by_day = entries_by_day(rows)
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("cell", parent=styles["Normal"], fontSize=7, leading=8.5)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        leftMargin=0.4 * inch,
        rightMargin=0.4 * inch,
        topMargin=0.4 * inch,
        bottomMargin=0.4 * inch,
    )
    data = [WEEKDAYS]
    for week in month_weeks(year, month):
        row = []
        for weekday, day in zip(WEEKDAYS, week):
            if day == 0:
                row.append("")
                continue
            lines = [f"<b>{weekday} {day}</b>"]
            for name, _craft, reason, shift, cover_text, _filled in by_day.get(day, []):
                entry = f"<b>{escape(name)}</b> - {escape(reason)}"
                if shift:
                    entry += f" ({escape(shift)})"
                if cover_text:
                    entry += f"<br/>&nbsp;&nbsp;{escape(cover_text)}"
                lines.append(entry)
            row.append(Paragraph("<br/>".join(lines), cell_style))
        data.append(row)
    column_width = (landscape(letter)[0] - 0.8 * inch) / 7
    table = Table(
        data,
        colWidths=[column_width] * 7,
        rowHeights=[0.25 * inch] + [1.05 * inch] * (len(data) - 1),
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTSIZE", (0, 0), (-1, 0), 9),
                ("ALIGN", (0, 0), (-1, 0), "CENTER"),
            ]
        )
    )
    title = f"{calendar.month_name[month]} {year} - Who is off{title_suffix}"
    doc.build([Paragraph(escape(title), styles["Heading2"]), table])
    return buffer.getvalue()
