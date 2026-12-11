from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import escape
from typing import LiteralString
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
import streamlit as st

from coverage_workflow import SHIFT_TIMES, shift_interval
from off_calendar import WEEKDAYS, month_weeks
from foreman_coverage import (
    candidates_for_slot,
    confirm_coverage,
    overtime_totals,
    refresh_confirmation_windows,
    report_time_off,
    report_timezone,
    require_foreman,
    rows,
    save_availability,
    save_information,
    set_interest,
    slot_start,
)


DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
SHIFT_LABELS = {"6-2PM": "6 AM–2 PM", "2-10PM": "2 PM–10 PM", "10-6AM": "10 PM–6 AM"}


def render_responsive_layout() -> None:
    st.html("""
        <style>
        [class*="st-key-phone_records_"] { display: none; }
        @media (max-width: 640px) {
            [data-testid="stAppViewBlockContainer"] {
                padding: 3rem 0.65rem 1.5rem !important;
            }
            [class*="st-key-phone_records_"] { display: block; }
            [class*="st-key-desktop_records_"] { display: none; }
            .foreman-record {
                border: 1px solid #767676; border-radius: 0.5rem;
                padding: 0.75rem; margin-bottom: 0.6rem;
                overflow-wrap: anywhere;
            }
            .foreman-record.you { border: 2px solid #4da3df; }
            .foreman-record dl { margin: 0; }
            .foreman-record dl div {
                display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr);
                gap: 0.5rem; padding: 0.2rem 0;
            }
            .foreman-record dt { font-weight: 600; }
            .foreman-record dd { margin: 0; }
            [data-testid="stButton"] button,
            [data-testid="stFormSubmitButton"] button,
            [data-testid="stPills"] button { min-height: 44px; }
            .st-key-foreman_section [role="radiogroup"] {
                display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
                width: 100% !important;
                min-width: 0 !important;
                max-width: 100% !important;
            }
            .st-key-foreman_section button { width: 100%; }
            .st-key-foreman_section [role="radio"] {
                min-height: 44px; width: 100%;
            }
            [class*="st-key-calendar_row_"] [data-testid="stHorizontalBlock"] {
                gap: 0.2rem; flex-wrap: nowrap;
            }
            [class*="st-key-calendar_row_"] [data-testid="stColumn"] {
                width: calc((100% - 1.2rem) / 7) !important;
                min-width: 0 !important; flex: 1 1 0 !important;
            }
            [class*="st-key-calendar_row_"] button {
                padding: 0.25rem !important; min-width: 0 !important;
                width: 100%; min-height: 44px;
            }
            [class*="st-key-calendar_row_"] [data-testid="stCaptionContainer"] p {
                font-size: 0.65rem; line-height: 1.2; text-align: center;
                overflow-wrap: normal;
            }
            .st-key-calendar_navigation [data-testid="stHorizontalBlock"] {
                flex-wrap: nowrap; gap: 0.25rem;
            }
            .st-key-calendar_navigation [data-testid="stColumn"] {
                min-width: 0 !important;
            }
            .st-key-calendar_navigation h3 { text-align: center; }
        }
        </style>
    """)


def render_records(data: pd.DataFrame, *, key: str, alt: str,
                   highlight: str | None = None) -> None:
    with st.container(key=f"desktop_records_{key}"):
        shown = data.style.apply(
            lambda row: ["background-color: #dceefb; color: #123b5d"
                         if row[highlight] else "" for _ in row], axis=1,
        ) if highlight else data
        st.dataframe(shown, hide_index=True, width="stretch", alt=alt)
    cards = []
    for record in data.to_dict("records"):
        fields = []
        for label, value in record.items():
            if isinstance(value, bool):
                text = "Yes" if value else "No"
            elif value is None or pd.isna(value):
                text = "—"
            elif isinstance(value, datetime):
                text = value.strftime("%m-%d-%Y %I:%M %p")
            elif isinstance(value, date):
                text = value.strftime("%m-%d-%Y")
            else:
                text = str(value)
            fields.append(f"<div><dt>{escape(str(label))}</dt><dd>{escape(text)}</dd></div>")
        selected = " you" if highlight and record[highlight] else ""
        cards.append(f'<article class="foreman-record{selected}"><dl>{"".join(fields)}</dl></article>')
    with st.container(key=f"phone_records_{key}"):
        st.html(f'<section aria-label="{escape(alt, quote=True)}">{"".join(cards)}</section>')


def query(database_url: str, sql: LiteralString, params: tuple = ()) -> list[dict]:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            return rows(cursor)


def action(callback, **kwargs) -> None:
    try:
        callback(**kwargs)
    except (ValueError, PermissionError, psycopg.Error) as error:
        st.error(f"Could not save: {error}")
    else:
        st.rerun()


def coverage_day_counts(jobs: list[dict]) -> dict[date, dict[str, int]]:
    counts: dict[date, dict[str, int]] = {}
    for job in jobs:
        day = counts.setdefault(job["work_date"], {"open": 0, "covered": 0, "cancelled": 0})
        status = "open" if job["status"] in ("blanked", "offered") else job["status"]
        day[status] += 1
    return counts


def calendar_day_status(counts: dict[str, int]) -> str:
    if counts["open"]:
        return "open"
    return "covered" if counts["covered"] else "neutral"


def adjacent_month(month: date, offset: int) -> date:
    year, index = divmod(month.year * 12 + month.month - 1 + offset, 12)
    return date(year, index + 1, 1)


def render_job_filter(jobs: list[dict], now: datetime, site_zone: ZoneInfo) -> list[dict]:
    today = now.astimezone(site_zone).date()
    st.subheader("Overtime needed")
    view = st.segmented_control(
        "Overtime needed", ["By date", "Open jobs", "History"],
        default="By date", key="foreman_jobs_view", wrap=True,
        label_visibility="collapsed",
    )
    if view == "History":
        jobs = [
            job for job in jobs
            if job["status"] in ("covered", "cancelled") or slot_start(job, site_zone) <= now
        ]
    else:
        jobs = [job for job in jobs if slot_start(job, site_zone) > now]
        if view == "Open jobs":
            return [job for job in jobs if job["status"] in ("blanked", "offered")]
        if view != "By date":
            return []
    month_key = "foreman_calendar_month"
    st.session_state.setdefault(month_key, today.replace(day=1))
    month = st.session_state[month_key]
    if view != "History" and month < today.replace(day=1):
        month = today.replace(day=1)
        st.session_state[month_key] = month

    def move_month(offset: int) -> None:
        st.session_state[month_key] = adjacent_month(st.session_state[month_key], offset)

    def current_month() -> None:
        st.session_state[month_key] = today.replace(day=1)
        st.session_state["foreman_calendar_day"] = today

    with st.container(key="calendar_navigation"):
        previous, heading, following = st.columns([1, 4, 1], vertical_alignment="center",
                                                 gap="xsmall", wrap=False)
    previous.button(
        "Previous", icon=":material/chevron_left:", help="Previous month", key="foreman_previous_month",
        on_click=move_month, args=(-1,),
        disabled=month == date.min or (view != "History" and month <= today.replace(day=1)),
        width="stretch",
    )
    heading.subheader(f"{month:%B %Y}")
    following.button(
        "Next", icon=":material/chevron_right:", help="Next month", key="foreman_next_month",
        on_click=move_month, args=(1,), disabled=month == date(9999, 12, 1),
        width="stretch",
    )
    st.button("This month", key="foreman_this_month", on_click=current_month)
    selected_key = "foreman_calendar_day"
    selected = st.session_state.get(selected_key, today)
    if ((selected.year, selected.month) != (month.year, month.month)
            or (view != "History" and selected < today)):
        selected = max(month, today) if view != "History" else month
        st.session_state[selected_key] = selected
    counts = coverage_day_counts(jobs)
    st.html("""
        <style>
        [class*="st-key-foreman_day_"] {
            border-radius: 0.5rem;
            box-sizing: border-box;
            width: 100% !important;
            min-width: 0 !important;
            max-width: 100% !important;
            height: 128px !important;
            min-height: 128px;
            max-height: 128px;
            padding: 0;
            gap: 0;
            align-self: stretch;
        }
        [class*="st-key-foreman_day_"] [data-testid="stElementContainer"] {
            width: 100% !important;
            min-width: 0 !important;
            max-width: 100% !important;
        }
        [class*="st-key-foreman_day_"] button {
            width: 100%;
            height: 128px;
            padding: 0.2rem;
        }
        [class*="st-key-foreman_day_"] button p {
            font-size: 0.75rem;
            line-height: 1.25;
            overflow-wrap: anywhere;
            text-align: center;
            margin: 0;
        }
        @media (max-width: 640px) {
            [class*="st-key-calendar_row_"] [data-testid="stHorizontalBlock"] {
                gap: 0.1rem;
            }
            [class*="st-key-foreman_day_"] button p {
                font-size: 0.65rem;
            }
        }
        [class*="st-key-foreman_day_open_"] button,
        [class*="st-key-foreman_day_open_"] button:hover,
        [class*="st-key-foreman_day_open_"] button:active {
            background-color: #b42318;
            border-color: #b42318;
            color: #ffffff;
        }
        [class*="st-key-foreman_day_covered_"] button,
        [class*="st-key-foreman_day_covered_"] button:hover,
        [class*="st-key-foreman_day_covered_"] button:active {
            background-color: #16703c;
            border-color: #16703c;
            color: #ffffff;
        }
        [class*="st-key-foreman_day_"][class*="_selected_"] button {
            outline: 3px solid #767676;
            outline-offset: 2px;
        }
        [class*="st-key-foreman_day_"] button:focus-visible {
            outline: 3px solid #767676;
            outline-offset: 2px;
        }
        </style>
    """)
    if view == "History":
        st.markdown("**:red[Red: unfilled jobs] · :green[Green: filled jobs]**")
        st.caption(
            "History shows covered and cancelled jobs, and shifts that started unfilled. "
            "Tap a day number to view them. An outline marks your selected date."
        )
    else:
        st.markdown("**:red[Red: coverage needed] · :green[Green: filled jobs]**")
        st.caption("Only shifts that have not started are shown. Past jobs are in History.")
    def select_day(work_date: date) -> None:
        st.session_state[selected_key] = work_date

    with st.container(key="calendar_row_weekdays"):
        weekday_columns = st.columns(7, gap="xsmall", wrap=False)
    for column, weekday in zip(weekday_columns, WEEKDAYS):
        column.caption(weekday)
    for index, week in enumerate(month_weeks(month.year, month.month)):
        with st.container(key=f"calendar_row_{index}"):
            day_columns = st.columns(7, gap="xsmall", wrap=False)
        for column, day in zip(day_columns, week):
            if not day:
                column.empty()
                continue
            work_date = date(month.year, month.month, day)
            if view != "History" and work_date < today:
                column.empty()
                continue
            totals = counts.get(work_date, {"open": 0, "covered": 0, "cancelled": 0})
            status = calendar_day_status(totals)
            selection = "selected" if work_date == selected else "unselected"
            lines = [f"**{day}**"]
            if totals["open"]:
                lines.append(f"{totals['open']} open")
            if totals["covered"]:
                lines.append(f"{totals['covered']} filled")
            if totals["cancelled"]:
                lines.append(f"{totals['cancelled']} cancelled")
            with column.container(key=f"foreman_day_{status}_{selection}_{work_date.isoformat()}"):
                st.button(
                    "  \n".join(lines), key=f"foreman_calendar_{work_date.isoformat()}", width="stretch",
                    type="secondary",
                    help=f"{work_date:%A, %B %d}: {totals['open']} open, "
                         f"{totals['covered']} covered, {totals['cancelled']} cancelled",
                    on_click=select_day, args=(work_date,),
                )
    st.write(f"**Jobs for {selected:%A, %B %d, %Y}**")
    selected_jobs = [job for job in jobs if job["work_date"] == selected]
    for job in selected_jobs:
        if job["status"] == "covered":
            description = job["job_symbol"] or job["extra_reason"] or "Extra coverage"
            cover = (
                f"Covered by {job['covering_name']}"
                if job["covering_name"] else "Covering foreman not recorded"
            )
            st.success(f"Job #{job['id']} · {description} · {SHIFT_LABELS[job['shift']]} — {cover}")
    return selected_jobs


@st.fragment(run_every="30s")
def render_board(database_url: str, username: str) -> None:
    refresh_confirmation_windows(database_url)
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            employee_number = require_foreman(cursor, username)
            site_zone = report_timezone(cursor)
            cursor.execute(
                """
                SELECT s.id, s.employee_number, u.name AS absent_name, s.job_symbol,
                    s.work_date, s.shift, s.status, s.created_at, s.updated_at,
                    covering.name AS covering_name, extra.reason AS extra_reason,
                    extra.requested_by AS requested_by
                FROM overtime.coverage_slots s
                LEFT JOIN overtime.users u ON u.employee_number=s.employee_number
                LEFT JOIN overtime.coverage_offers o ON o.id=s.assigned_offer_id
                LEFT JOIN overtime.users covering ON covering.employee_number=o.employee_number
                LEFT JOIN overtime.extra_staffing_requests extra ON extra.id=s.extra_request_id
                WHERE s.craft='Foremen'
                ORDER BY (s.status IN ('blanked','offered')) DESC, s.work_date, s.shift, s.id
                """
            )
            jobs = rows(cursor)
            now = datetime.now(site_zone)
            upcoming_jobs = [job for job in jobs if slot_start(job, site_zone) > now]
            open_count = sum(job["status"] in ("blanked", "offered") for job in upcoming_jobs)
            filled_count = sum(job["status"] == "covered" for job in upcoming_jobs)
            jobs = render_job_filter(jobs, now, site_zone)
            if not jobs:
                st.info("No jobs in this view. Choose another date or view.")
            else:
                display = [{
                    "Job #": job["id"],
                    "Date": job["work_date"],
                    "Shift": SHIFT_LABELS[job["shift"]],
                    "Job symbol": job["job_symbol"] or job["extra_reason"] or "Extra coverage",
                    "Reported off": job["absent_name"] or job["requested_by"] or "Extra coverage",
                    "Status": (
                        "Unfilled (shift started)"
                        if job["status"] in ("blanked", "offered")
                        and slot_start(job, site_zone) <= now
                        else {"blanked": "Open", "offered": "Open",
                              "covered": "Covered", "cancelled": "Cancelled"}[job["status"]]
                    ),
                    "Covered by": job["covering_name"] or "",
                    "Reported": job["created_at"].astimezone(site_zone).strftime("%m-%d-%Y %I:%M %p"),
                } for job in jobs]
                render_records(pd.DataFrame(display), key="jobs",
                             alt="Foreman coverage jobs for the selected view or calendar date.")
                labels = {job["id"]: (
                    f"#{job['id']} · {job['work_date']:%m-%d-%Y} · "
                    f"{SHIFT_LABELS[job['shift']]} · {job['job_symbol'] or job['extra_reason'] or 'Extra coverage'}"
                ) for job in jobs}
                selected = st.selectbox("View a job", list(labels), format_func=lambda value: labels[value],
                                        key="foreman_board_job")
                job = next(job for job in jobs if job["id"] == selected)
                with st.container(border=True):
                    st.write(f"**Job #{selected} · {job['work_date']:%m-%d-%Y}**")
                    st.write(SHIFT_LABELS[job["shift"]])
                    st.write(job["job_symbol"] or job["extra_reason"] or "Extra coverage")
                    st.caption("Reported: " + job["created_at"].astimezone(site_zone).strftime(
                        "%m-%d-%Y %I:%M %p"))
                if job["status"] == "covered":
                    st.success(f"Covered by {job['covering_name'] or 'the recorded foreman'}.")
                elif job["status"] == "cancelled":
                    st.info("This coverage need was cancelled. Its history remains visible.")
                else:
                    remaining = slot_start(job, site_zone) - datetime.now(timezone.utc)
                    if remaining.total_seconds() <= 0:
                        st.warning("This shift has already started and remains visibly unfilled.")
                    else:
                        hours = remaining.total_seconds() / 3600
                        st.info(f"Open · {hours:.1f} hours until shift start. "
                                "Coordinate promptly for short-notice coverage.")
                        candidates = candidates_for_slot(cursor, job)
                        cursor.execute(
                            "SELECT employee_number,confirmation_deadline FROM overtime.foreman_interests "
                            "WHERE slot_id=%s AND status='active'", (selected,),
                        )
                        active = cursor.fetchone()
                        preferred = [active[0]] if active else []
                        if preferred:
                            names = [person["name"] for person in candidates
                                     if person["employee_number"] in preferred]
                            st.info("First in line: " + ", ".join(names)
                                    + f" · Confirm by {active[1].astimezone(site_zone):%m-%d-%Y %I:%M %p %Z}")
                        else:
                            st.info("No eligible foreman has expressed interest yet.")
                        render_records(pd.DataFrame([{
                            "Foreman": person["name"],
                            "Credited hours": float(person["hours"]),
                            "Employee number": person["employee_number"],
                            "Interested": person["interested"],
                            "Saved availability": person["available"],
                            "Can cover": person["eligible"],
                            "Conflict": person["reason"] or "",
                        } for person in candidates]), key="candidates",
                            alt="Foremen ordered by credited hours and seniority, with interest and conflicts.")
                        person = next(person for person in candidates
                                      if person["employee_number"] == employee_number)
                        cursor.execute(
                            "SELECT status FROM overtime.foreman_interests "
                            "WHERE slot_id=%s AND employee_number=%s", (selected, employee_number),
                        )
                        own_interest = cursor.fetchone()
                        skipped = bool(own_interest and own_interest[0] in ("expired", "passed"))
                        if skipped:
                            st.info("You passed or missed your window and are skipped for this job. No hours charged.")
                        st.caption(
                            "Saved availability is a guide, not a barrier: expressing interest "
                            "means you are available for this particular job. Regular-shift, "
                            "time-off and confirmed-coverage conflicts still prevent confirmation."
                        )
                        if st.button(
                            "Pass on this job" if person["interested"] else "Put my name in",
                            key=f"foreman_interest_{selected}",
                            width="stretch",
                            disabled=skipped or (not person["eligible"] and not person["interested"]),
                        ):
                            action(set_interest, database_url=database_url, username=username,
                                   slot_id=selected, interested=not person["interested"])
                        if st.button("Confirm I'll work", key=f"foreman_confirm_{selected}",
                                     type="primary", disabled=employee_number not in preferred,
                                     width="stretch"):
                            action(confirm_coverage, database_url=database_url,
                                   username=username, slot_id=selected)
                        st.caption("Confirming commits you to work and credits the shift hours immediately.")
    st.divider()
    st.write(
        f"Upcoming jobs: {open_count} open and {filled_count} covered."
    )
    st.button("Refresh jobs", key="refresh_foreman_board")


@st.fragment(run_every="30s")
def render_overtime_totals(database_url: str, employee_number: str) -> None:
    st.subheader("Overtime totals")
    st.caption(
        "Lowest hour totals first; lower employee number breaks ties. "
        "Hours count on confirmation, including future shifts—not verified hours worked. "
        "Your row is marked You and highlighted."
    )
    with psycopg.connect(database_url) as conn:
        totals = overtime_totals(conn.cursor())
        cursor = conn.cursor()
        site_zone = report_timezone(cursor)
        cursor.execute("SELECT MAX(created_at) FROM overtime.coverage_balance_resets")
        reset_at = cursor.fetchone()[0]
    if reset_at is not None:
        st.write("**Since last reset: "
                 + reset_at.astimezone(site_zone).strftime("%m-%d-%Y %I:%M %p %Z") + "**")
    else:
        st.write("**All recorded overtime · No balance reset**")
    if not totals:
        st.info("No active foremen to show.")
        return
    table = pd.DataFrame([{
        "Foreman": person["name"],
        "Employee number": person["employee_number"],
        "Hour totals": float(person["hours"]),
        "You": person["employee_number"] == employee_number,
    } for person in totals])
    render_records(table, key="totals", highlight="You",
                 alt="All foremen ranked by credited overtime hours and employee number, with your row highlighted.")
    st.subheader("View overtime history")
    labels = {person["employee_number"]: (
        f"{person['name']} · #{person['employee_number']}"
        + (" · You" if person["employee_number"] == employee_number else "")
    ) for person in totals}
    numbers = list(labels)
    selected = st.selectbox(
        "Foreman", numbers,
        index=numbers.index(employee_number) if employee_number in numbers else 0,
        format_func=lambda value: labels[value], key="overtime_history_foreman",
    )
    history = query(database_url, """
        SELECT s.id AS "Job #", s.work_date AS "Date", s.shift AS "Shift",
            COALESCE(s.job_symbol, extra.reason, 'Extra coverage') AS "Job",
            l.hours AS "Recorded hours",
            CASE o.status
                WHEN 'accepted' THEN 'Confirmed'
                WHEN 'declined' THEN 'Declined'
                WHEN 'cancelled_after_acceptance' THEN 'Cancelled after confirmation'
                WHEN 'no_show' THEN 'No-show'
                ELSE o.status
            END AS "Status",
            CASE WHEN l.outcome='accepted' AND o.status='accepted'
                AND l.created_at>COALESCE(
                    (SELECT MAX(created_at) FROM overtime.coverage_balance_resets),
                    '-infinity'::timestamptz)
                THEN l.hours ELSE 0 END AS "Counts toward total",
            l.created_at AS "Recorded at"
        FROM overtime.coverage_overtime_ledger l
        JOIN overtime.coverage_offers o ON o.id=l.offer_id
        JOIN overtime.coverage_slots s ON s.id=o.slot_id
        LEFT JOIN overtime.extra_staffing_requests extra ON extra.id=s.extra_request_id
        WHERE l.employee_number=%s
        ORDER BY s.work_date DESC, l.created_at DESC, l.id DESC
        """, (selected,))
    st.caption(
        "Recorded hours preserve history. Only Counts toward total contributes to today's balance; "
        "declines, cancellations, no-shows and entries before a balance reset count as zero."
    )
    if history:
        with psycopg.connect(database_url) as conn:
            site_zone = report_timezone(conn.cursor())
        for entry in history:
            entry["Shift"] = SHIFT_LABELS.get(entry["Shift"], entry["Shift"])
            entry["Recorded at"] = entry["Recorded at"].astimezone(site_zone).strftime(
                "%m-%d-%Y %I:%M %p %Z"
            )
        render_records(pd.DataFrame(history), key="overtime_history",
                     alt="Selected foreman's overtime history, recorded hours, status and hours counting toward the current total.")
    else:
        st.info("No overtime history for this foreman.")


def render_time_off(database_url: str, username: str, employee_number: str) -> None:
    with psycopg.connect(database_url) as conn:
        site_zone = report_timezone(conn.cursor())
    st.subheader("Report off work")
    st.caption(
        "Reporting time off immediately posts your scheduled working shifts to everyone's "
        "Overtime needed tab. Scheduled days off do not create openings. Reasons and notes stay private."
    )
    with st.form("foreman_report_off"):
        dates = st.date_input("Day or date range", value=(datetime.now(site_zone).date(),),
                              format="MM-DD-YYYY")
        reason = st.selectbox("Reason", [
            "Vacation Week", "Vacation Day", "Sick Day", "Personal Day", "FMLA",
            "Training at another site", "No Pay", "Other",
        ], index=None)
        notes = st.text_input("Private notes")
        if st.form_submit_button("Report time off", type="primary", width="stretch"):
            if not isinstance(dates, tuple) or not dates:
                st.error("Select a day or a complete date range.")
            elif reason is None:
                st.error("Select a reason.")
            else:
                try:
                    count = report_time_off(
                        database_url, username=username, start_date=dates[0],
                        end_date=dates[-1], reason=reason, notes=notes,
                    )
                except (ValueError, PermissionError, psycopg.Error) as error:
                    st.error(f"Could not report time off: {error}")
                else:
                    st.success(f"Time off recorded. {count} coverage job(s) posted.")
    reports = query(database_url, """
        SELECT request_date AS "Date", reason AS "Reason", notes AS "Private notes",
            CASE status WHEN 'rejected' THEN 'Dismissed' ELSE 'Recorded' END AS "Status",
            submitted_at AS "Reported"
        FROM overtime.requests WHERE employee_number=%s AND request_type='report_off'
        ORDER BY request_date DESC, id DESC
        """, (employee_number,))
    st.subheader("My reported time off")
    if reports:
        render_records(pd.DataFrame(reports), key="report_off",
                     alt="Your own reported time off and private reasons.")
    else:
        st.info("You have not reported time off.")


def render_availability(database_url: str, username: str, employee_number: str) -> None:
    with psycopg.connect(database_url) as conn:
        site_zone = report_timezone(conn.cursor())
    today = datetime.now(site_zone).date()
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)
    saved = query(database_url, """
        SELECT availability_day, shift, repeats_weekly, notification_method
        FROM overtime.requests WHERE employee_number=%s AND request_type='overtime'
            AND status<>'rejected' AND availability_day IS NOT NULL
            AND (repeats_weekly OR request_date>=%s)
        ORDER BY submitted_at DESC
        """, (employee_number, week_start))
    st.subheader("My availability")
    st.caption("Choose the hours you are available. This does not commit you to any job.")
    with st.form("foreman_availability"):
        all_shifts = st.checkbox("Available every day and shift, every week")
        repeats = st.checkbox("Repeat every week", value=bool(saved and saved[0]["repeats_weekly"]))
        availability = {}
        for day in DAYS:
            availability[day] = st.pills(
                day, list(SHIFT_TIMES), format_func=lambda value: SHIFT_LABELS[value], selection_mode="multi",
                default=list({row["shift"] for row in saved if row["availability_day"] == day}),
                key=f"foreman_available_{day}",
                wrap=True,
            ) or []
        notification = st.selectbox("Contact preference", ["Email", "Text", "Both"],
                                    index=["Email", "Text", "Both"].index(
                                        saved[0]["notification_method"]
                                        if saved and saved[0]["notification_method"] in ("Email", "Text", "Both")
                                        else "Email"))
        st.caption("Notifications appear in-app. Email requires SMTP; SMS delivery is not implemented.")
        if st.form_submit_button("Save availability", type="primary", width="stretch"):
            action(save_availability, database_url=database_url, username=username,
                   availability=availability, repeats_weekly=repeats,
                   all_shifts=all_shifts, notification_method=notification)
    st.subheader("Saved available hours")
    if saved:
        render_records(pd.DataFrame([{
            "Day": row["availability_day"], "Hours": SHIFT_LABELS.get(row["shift"], row["shift"]),
            "Repeats weekly": bool(row["repeats_weekly"]),
        } for row in saved]), key="availability", alt="Your saved overtime availability.")
    else:
        st.info("No availability saved. You can still express interest in a particular opening.")


def group_my_overtime(history: list[dict], site_zone: ZoneInfo, now: datetime) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {"confirmed": [], "interested": [], "past": []}
    for row in history:
        start, end = shift_interval(row["Date"], row["Shift"])
        start = start.replace(tzinfo=site_zone)
        end = end.replace(tzinfo=site_zone)
        display = {
            "Job #": row["Job #"],
            "Date": row["Date"],
            "Shift": SHIFT_LABELS[row["Shift"]],
            "Job symbol": row["Job symbol"] or "Extra coverage",
            "My status": row["My status"],
            "Credited hours": row["Credited hours"],
        }
        if row["My status"] == "Confirmed" and end > now:
            seconds = (start.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
            if seconds <= 0:
                reminder = "In progress"
            else:
                minutes = max(1, int((seconds + 59) // 60))
                days, minutes = divmod(minutes, 24 * 60)
                hours, minutes = divmod(minutes, 60)
                reminder = f"Starts in {f'{days}d ' if days else ''}{hours}h {minutes}m"
            display["Reminder"] = reminder
            display["Starts"] = start.strftime("%m-%d-%Y %I:%M %p %Z")
            display["Ends"] = end.strftime("%m-%d-%Y %I:%M %p %Z")
            groups["confirmed"].append(display)
        elif row["My status"] in ("Interested", "Your turn to confirm") and start > now:
            deadline = row.get("Confirm by")
            if deadline:
                display["Confirm by"] = deadline.astimezone(site_zone).strftime("%m-%d-%Y %I:%M %p %Z")
            else:
                display["Confirm by"] = "Waiting for your turn"
            groups["interested"].append(display)
        else:
            if row["My status"] == "Interested":
                display["My status"] = "Unfilled shift started"
            groups["past"].append(display)
    shift_starts = {SHIFT_LABELS[shift]: times[0] for shift, times in SHIFT_TIMES.items()}
    for name, group in groups.items():
        group.sort(key=lambda row: (row["Date"], shift_starts[row["Shift"]], row["Job #"]),
                   reverse=name == "past")
    return groups


@st.fragment(run_every="60s")
def render_my_coverage(database_url: str, employee_number: str) -> None:
    st.subheader("My overtime")
    refresh_confirmation_windows(database_url)
    with psycopg.connect(database_url) as conn:
        site_zone = report_timezone(conn.cursor())
        mine = next((person for person in overtime_totals(conn.cursor())
                     if person["employee_number"] == employee_number), None)
    history = query(database_url, """
        SELECT s.id AS "Job #", s.work_date AS "Date", s.shift AS "Shift",
            COALESCE(s.job_symbol, extra.reason, 'Extra coverage') AS "Job symbol",
            CASE WHEN o.status='accepted' THEN 'Confirmed'
                 WHEN s.status='covered' THEN 'Covered by another foreman'
                 WHEN s.status='cancelled' THEN 'Cancelled'
                 WHEN o.status IS NOT NULL THEN o.status
                 WHEN i.status='expired' THEN 'Window missed - skipped'
                 WHEN i.status='passed' THEN 'Passed - skipped'
                 WHEN i.status='active' THEN 'Your turn to confirm'
                 ELSE 'Interested' END AS "My status",
            i.confirmation_deadline AS "Confirm by",
            CASE WHEN o.status='accepted' THEN o.scheduled_hours ELSE 0 END AS "Credited hours"
        FROM overtime.coverage_slots s
        LEFT JOIN overtime.extra_staffing_requests extra ON extra.id=s.extra_request_id
        LEFT JOIN overtime.foreman_interests i
            ON i.slot_id=s.id AND i.employee_number=%s
        LEFT JOIN overtime.coverage_offers o
            ON o.slot_id=s.id AND o.employee_number=%s
        WHERE s.craft='Foremen' AND (i.employee_number IS NOT NULL OR o.id IS NOT NULL)
        ORDER BY s.work_date DESC, s.id DESC, o.id DESC
        """, (employee_number, employee_number))
    groups = group_my_overtime(history, site_zone, datetime.now(timezone.utc))
    st.subheader("Upcoming coverage I agreed to work")
    st.caption("These are commitments, not expressions of interest. Reminders refresh every minute.")
    if groups["confirmed"]:
        next_job = groups["confirmed"][0]
        st.info(
            f"Job #{next_job['Job #']} · {next_job['Job symbol']} · {next_job['Reminder']}. "
            f"Start: {next_job['Starts']}. End: {next_job['Ends']}."
        )
        render_records(pd.DataFrame(groups["confirmed"]), key="my_confirmed",
                     alt="Confirmed upcoming and in-progress overtime, with start and end times and reminders.")
    else:
        st.info("You have no upcoming confirmed coverage.")
    st.subheader("Jobs I'm interested in")
    st.caption("You have not agreed to cover these jobs. Confirm coverage on the Overtime needed tab.")
    for entry in groups["interested"]:
        if entry["My status"] == "Your turn to confirm":
            st.warning(f"Your turn: job #{entry['Job #']} · {entry['Shift']} · "
                       f"Confirm by {entry['Confirm by']}.")
            if st.button("Confirm I'll work", key=f"my_confirm_{entry['Job #']}", type="primary",
                         width="stretch"):
                account = query(database_url, "SELECT username FROM overtime.user_accounts "
                                "WHERE employee_number=%s AND is_active ORDER BY username LIMIT 1",
                                (employee_number,))[0]["username"]
                action(confirm_coverage, database_url=database_url, username=account, slot_id=entry["Job #"])
            if st.button("Pass on this job", key=f"my_pass_{entry['Job #']}", width="stretch"):
                account = query(database_url, "SELECT username FROM overtime.user_accounts "
                                "WHERE employee_number=%s AND is_active ORDER BY username LIMIT 1",
                                (employee_number,))[0]["username"]
                action(set_interest, database_url=database_url, username=account,
                       slot_id=entry["Job #"], interested=False)
    if groups["interested"]:
        render_records(pd.DataFrame(groups["interested"]), key="my_interest",
                     alt="Open future jobs you expressed interest in but have not committed to cover.")
    else:
        st.info("You have no pending interest in open jobs.")
    st.subheader("Past overtime & closed jobs")
    st.caption("History includes past coverage and jobs covered by someone else or cancelled.")
    if groups["past"]:
        render_records(pd.DataFrame(groups["past"]), key="my_past",
                     alt="Your past overtime, closed jobs, and historical outcomes with credited hours.")
    else:
        st.info("No past overtime or closed jobs to show.")
    st.divider()
    if mine is not None:
        st.metric("My credited overtime hours", f"{mine['hours']:g}")
    st.caption("Hours count when coverage is confirmed, not after attendance verification.")


def render_information(database_url: str, username: str, employee_number: str) -> None:
    profile = query(database_url, """
        SELECT name, phone, email, job_symbol, shift
        FROM overtime.users WHERE employee_number=%s
        """, (employee_number,))[0]
    st.subheader("My information")
    with st.form("foreman_information"):
        name = st.text_input("Name", value=profile["name"])
        phone = st.text_input("Phone", value=profile["phone"] or "")
        email = st.text_input("Email", value=profile["email"] or "")
        symbol = st.text_input("Foremen job symbol", value=profile["job_symbol"] or "",
                               placeholder="SMV-04-SS")
        shifts = list(SHIFT_TIMES)
        shift = st.selectbox("Regular shift", shifts, format_func=lambda value: SHIFT_LABELS[value],
                             index=shifts.index(profile["shift"]) if profile["shift"] in shifts else 0)
        if st.form_submit_button("Save my information", type="primary", width="stretch"):
            action(save_information, database_url=database_url, username=username,
                   name=name, phone=phone, email=email, job_symbol=symbol.strip().upper(),
                   shift=shift)


def render_foreman_portal(database_url: str, username: str) -> None:
    render_responsive_layout()
    try:
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cursor:
                employee_number = require_foreman(cursor, username)
                report_timezone(cursor)
        section = st.segmented_control(
            "Foreman self-service",
            ["Overtime needed", "Report off work", "My availability",
             "My overtime", "Overtime totals", "My information"],
            default="Overtime needed", key="foreman_section", width="stretch", wrap=True,
        )
        if section == "Overtime needed":
            render_board(database_url, username)
        elif section == "Report off work":
            render_time_off(database_url, username, employee_number)
        elif section == "My availability":
            render_availability(database_url, username, employee_number)
        elif section == "My overtime":
            render_my_coverage(database_url, employee_number)
        elif section == "Overtime totals":
            render_overtime_totals(database_url, employee_number)
        elif section == "My information":
            render_information(database_url, username, employee_number)
        st.divider()
        notifications = query(database_url, """
            SELECT message AS "Notification", created_at AS "Received"
            FROM overtime.coverage_notifications WHERE username=%s
            ORDER BY id DESC LIMIT 20
            """, (username,))
        if notifications:
            with st.expander("Recent coverage updates"):
                render_records(pd.DataFrame(notifications), key="notifications",
                             alt="Your most recent coverage notifications.")
    except (ValueError, PermissionError, psycopg.Error) as error:
        st.error(f"Could not load the foreman portal: {error}")
