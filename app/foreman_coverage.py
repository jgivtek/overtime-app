from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from coverage_workflow import (
    DAY_OFF_CODES,
    SHIFT_TIMES,
    employee_schedule,
    insert_notification,
    intervals_overlap,
    shift_interval,
)


BOARD_LOCK = "overtime.foreman_coverage"
BOARD_MIGRATION = "foreman-self-service-v1"


def rows(cursor: psycopg.Cursor) -> list[dict]:
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def require_foreman(cursor: psycopg.Cursor, username: str) -> str:
    cursor.execute(
        """
        SELECT u.employee_number
        FROM overtime.user_accounts a
        JOIN overtime.users u USING (employee_number)
        WHERE a.username=%s AND a.is_active AND u.is_active AND u.craft='Foremen'
        """,
        (username,),
    )
    actor = cursor.fetchone()
    if actor is None:
        raise PermissionError("This portal is only available to active Foremen employees.")
    return actor[0]


@contextmanager
def board_transaction(database_url: str, username: str):
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            # Serialize confirmations across jobs so totals and conflicts cannot race.
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (BOARD_LOCK,))
            employee_number = require_foreman(cursor, username)
            yield cursor, employee_number


def report_timezone(cursor: psycopg.Cursor) -> ZoneInfo:
    cursor.execute("SELECT report_timezone FROM overtime.coverage_config WHERE config_id=1")
    config = cursor.fetchone()
    if config is None or not config[0]:
        raise ValueError("The site time zone must be configured before using coverage.")
    try:
        return ZoneInfo(config[0])
    except ZoneInfoNotFoundError as error:
        raise ValueError("The configured site time zone is invalid.") from error


def slot_start(slot: dict, site_zone: ZoneInfo) -> datetime:
    return shift_interval(slot["work_date"], slot["shift"])[0].replace(tzinfo=site_zone)


def notify_foremen(cursor: psycopg.Cursor, message: str) -> None:
    cursor.execute(
        """
        INSERT INTO overtime.coverage_notifications (username, message)
        SELECT a.username, %s
        FROM overtime.user_accounts a JOIN overtime.users u USING (employee_number)
        WHERE a.is_active AND u.is_active AND u.craft='Foremen'
        """,
        (message,),
    )


def publish_report(
    cursor: psycopg.Cursor, *, employee_number: str, username: str,
    work_date: date, reason: str, request_id: int, submitted_at: datetime,
) -> int | None:
    employee, shift = employee_schedule(cursor, employee_number, work_date)
    if shift is None:
        return None
    if shift not in SHIFT_TIMES or (employee["job_symbol"] or "")[-2:] not in DAY_OFF_CODES:
        raise ValueError("Your regular schedule is incomplete. Update your job symbol and shift first.")
    cursor.execute(
        """
        SELECT id, status FROM overtime.coverage_absences
        WHERE employee_number=%s AND %s BETWEEN start_date AND end_date
        ORDER BY (status='active') DESC, id DESC LIMIT 1
        """,
        (employee_number, work_date),
    )
    existing = cursor.fetchone()
    if existing is not None:
        if existing[1] == "cancelled":
            return None
        absence_id = existing[0]
    else:
        cursor.execute(
            """
            INSERT INTO overtime.coverage_absences
                (employee_number, created_by, start_date, end_date, reason,
                 admin_note, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (employee_number, username, work_date, work_date, reason,
             f"Employee request #{request_id}", submitted_at),
        )
        absence_id = cursor.fetchone()[0]
        cursor.execute(
            """
            INSERT INTO overtime.coverage_absence_history
                (absence_id, changed_by, action, details)
            VALUES (%s, %s, 'created', %s)
            """,
            (absence_id, username, f"Self-reported time off; request #{request_id}"),
        )
    cursor.execute(
        """
        INSERT INTO overtime.coverage_slots
            (absence_id, employee_number, work_date, job_symbol, craft, shift, created_at)
        VALUES (%s, %s, %s, %s, 'Foremen', %s, %s)
        ON CONFLICT (absence_id, work_date) DO NOTHING RETURNING id
        """,
        (absence_id, employee_number, work_date, employee["job_symbol"], shift, submitted_at),
    )
    created = cursor.fetchone()
    return created[0] if created else None


def ensure_foreman_schema(database_url: str) -> None:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (BOARD_LOCK,))
            cursor.execute(
                "SELECT 1 FROM overtime.coverage_schema_migrations WHERE checksum=%s",
                (BOARD_MIGRATION,),
            )
            if cursor.fetchone():
                ensure_confirmation_columns(cursor)
                return
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS overtime.foreman_interests (
                    slot_id BIGINT NOT NULL REFERENCES overtime.coverage_slots(id),
                    employee_number TEXT NOT NULL
                        REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
                    interested_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (slot_id, employee_number)
                )
                """
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_config
                SET automatic_fallback_enabled=FALSE, emergency_enabled=FALSE,
                    updated_at=CURRENT_TIMESTAMP WHERE config_id=1
                """
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_offers o
                SET status='cancelled_before_acceptance', responded_at=CURRENT_TIMESTAMP
                FROM overtime.coverage_slots s
                WHERE o.slot_id=s.id AND o.status='offered'
                """
            )
            cursor.execute(
                "UPDATE overtime.coverage_slots SET status='blanked' WHERE status='offered'"
            )
            cursor.execute(
                """
                SELECT DISTINCT ON (r.id)
                    r.id, r.employee_number, r.request_date, r.reason, r.submitted_at,
                    a.username
                FROM overtime.requests r
                JOIN overtime.users u USING (employee_number)
                JOIN overtime.user_accounts a USING (employee_number)
                WHERE r.request_type='report_off' AND r.status<>'rejected'
                    AND u.craft='Foremen' AND u.is_active
                ORDER BY r.id, a.username
                """
            )
            for report in rows(cursor):
                publish_report(
                    cursor, employee_number=report["employee_number"],
                    username=report["username"], work_date=report["request_date"],
                    reason=report["reason"] or "Reported off", request_id=report["id"],
                    submitted_at=report["submitted_at"],
                )
            cursor.execute(
                """
                UPDATE overtime.requests r SET status='approved'
                FROM overtime.users u
                WHERE r.employee_number=u.employee_number AND u.craft='Foremen'
                    AND r.request_type='report_off' AND r.status='pending'
                """
            )
            cursor.execute(
                "INSERT INTO overtime.coverage_schema_migrations (checksum) VALUES (%s)",
                (BOARD_MIGRATION,),
            )
            ensure_confirmation_columns(cursor)


def ensure_confirmation_columns(cursor: psycopg.Cursor) -> None:
    migration = "foreman-confirmation-windows-v1"
    cursor.execute(
        "SELECT 1 FROM overtime.coverage_schema_migrations WHERE checksum=%s", (migration,)
    )
    if cursor.fetchone():
        return
    cursor.execute("""
        ALTER TABLE overtime.foreman_interests
            ADD COLUMN status TEXT NOT NULL DEFAULT 'waiting'
                CHECK (status IN ('waiting','active','expired','passed','confirmed')),
            ADD COLUMN confirmation_started_at TIMESTAMPTZ,
            ADD COLUMN confirmation_deadline TIMESTAMPTZ
    """)
    cursor.execute(
        "INSERT INTO overtime.coverage_schema_migrations (checksum) VALUES (%s)", (migration,)
    )


def confirmation_deadline(start: datetime, now: datetime) -> datetime:
    start = start.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    lead = start - now
    window = (timedelta(hours=12) if lead > timedelta(hours=24)
              else timedelta(hours=2) if lead >= timedelta(hours=6)
              else timedelta(minutes=30))
    return min(start, now + window)


def advance_confirmation(cursor: psycopg.Cursor, slot: dict, now: datetime) -> dict | None:
    start = slot_start(slot, report_timezone(cursor))
    cursor.execute(
        "SELECT employee_number, confirmation_deadline FROM overtime.foreman_interests "
        "WHERE slot_id=%s AND status='active'", (slot["id"],),
    )
    active = cursor.fetchone()
    candidates = candidates_for_slot(cursor, slot)
    if active:
        person = next((p for p in candidates if p["employee_number"] == active[0]), None)
        if active[1] > now and start > now and person and person["eligible"]:
            return {"employee_number": active[0], "deadline": active[1]}
        status = "expired" if active[1] <= now or start <= now else "passed"
        cursor.execute(
            "UPDATE overtime.foreman_interests SET status=%s WHERE slot_id=%s AND employee_number=%s",
            (status, slot["id"], active[0]),
        )
        cursor.execute(
            "SELECT username FROM overtime.user_accounts WHERE employee_number=%s AND is_active",
            (active[0],),
        )
        for (username,) in cursor.fetchall():
            insert_notification(cursor, username,
                                f"Your confirmation window for job #{slot['id']} ended. "
                                "You are skipped for this job; no hours were charged.")
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor,event,detail) VALUES (NULL,%s,%s)",
            ("foreman_confirmation_ended", f"job #{slot['id']}; employee {active[0]}; {status}"),
        )
        candidates = candidates_for_slot(cursor, slot)
    if start <= now:
        cursor.execute(
            "UPDATE overtime.foreman_interests SET status='expired' "
            "WHERE slot_id=%s AND status='waiting'", (slot["id"],),
        )
        return None
    preferred, _ = preferred_foremen(candidates)
    if not preferred:
        return None
    employee_number = preferred[0]
    deadline = confirmation_deadline(start, now)
    cursor.execute(
        "UPDATE overtime.foreman_interests SET status='active', confirmation_started_at=%s, "
        "confirmation_deadline=%s WHERE slot_id=%s AND employee_number=%s",
        (now, deadline, slot["id"], employee_number),
    )
    cursor.execute(
        "SELECT username FROM overtime.user_accounts WHERE employee_number=%s AND is_active",
        (employee_number,),
    )
    local_deadline = deadline.astimezone(report_timezone(cursor))
    for (username,) in cursor.fetchall():
        insert_notification(cursor, username,
                            f"You are first in line for job #{slot['id']}. Confirm I'll work or pass "
                            f"by {local_deadline:%m-%d-%Y %I:%M %p %Z}. No response skips you for this job.")
    return {"employee_number": employee_number, "deadline": deadline}


def refresh_confirmation_windows(database_url: str) -> int:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (BOARD_LOCK,))
            cursor.execute(
                "SELECT id, employee_number,work_date,shift FROM overtime.coverage_slots "
                "WHERE craft='Foremen' AND status IN ('blanked','offered') "
                "AND EXISTS (SELECT 1 FROM overtime.foreman_interests i "
                "WHERE i.slot_id=coverage_slots.id AND i.status IN ('waiting','active')) ORDER BY id"
            )
            slots = rows(cursor)
            now = datetime.now(timezone.utc)
            for slot in slots:
                advance_confirmation(cursor, slot, now)
            return len(slots)


def report_time_off(
    database_url: str, *, username: str, start_date: date, end_date: date,
    reason: str, notes: str = "",
) -> int:
    if end_date < start_date:
        raise ValueError("The end date must be on or after the start date.")
    if (end_date - start_date).days > 365:
        raise ValueError("Report at most one year of time off at a time.")
    if not reason.strip():
        raise ValueError("Select a reason for reporting off.")
    with board_transaction(database_url, username) as (cursor, employee_number):
        today = datetime.now(report_timezone(cursor)).date()
        if start_date < today:
            raise ValueError("New time-off reports cannot start in the past.")
        cursor.execute(
            """
            SELECT 1 FROM overtime.requests
            WHERE employee_number=%s AND request_type='report_off' AND status<>'rejected'
                AND request_date BETWEEN %s AND %s LIMIT 1
            """,
            (employee_number, start_date, end_date),
        )
        if cursor.fetchone():
            raise ValueError("You have already reported time off within these dates.")
        cursor.execute(
            """
            SELECT 1 FROM overtime.coverage_absences
            WHERE employee_number=%s AND status='active'
                AND start_date<=%s AND end_date>=%s LIMIT 1
            """,
            (employee_number, end_date, start_date),
        )
        if cursor.fetchone():
            raise ValueError("You already have an absence within these dates.")
        cursor.execute(
            """
            SELECT s.work_date, s.shift FROM overtime.coverage_offers o
            JOIN overtime.coverage_slots s ON s.id=o.slot_id
            WHERE o.employee_number=%s AND o.status='accepted' AND s.status='covered'
                AND s.work_date BETWEEN %s AND %s
            """,
            (employee_number, start_date - timedelta(days=1), end_date),
        )
        absence_interval = (
            datetime.combine(start_date, datetime.min.time()),
            datetime.combine(end_date + timedelta(days=1), datetime.min.time()),
        )
        if any(intervals_overlap(absence_interval, shift_interval(day, shift))
               for day, shift in cursor.fetchall()):
            raise ValueError("You have confirmed coverage during this time. Arrange its replacement first.")
        count = 0
        group = f"foreman-{employee_number}-{datetime.now(timezone.utc).isoformat()}"
        for offset in range((end_date - start_date).days + 1):
            work_date = start_date + timedelta(days=offset)
            cursor.execute(
                """
                INSERT INTO overtime.requests
                    (employee_number, request_type, request_date, reason, notes,
                     status, request_group_id)
                VALUES (%s, 'report_off', %s, %s, %s, 'approved', %s)
                RETURNING id, submitted_at
                """,
                (employee_number, work_date, reason.strip(), notes.strip(), group),
            )
            request_id, submitted_at = cursor.fetchone()
            slot_id = publish_report(
                cursor, employee_number=employee_number, username=username,
                work_date=work_date, reason=reason.strip(),
                request_id=request_id, submitted_at=submitted_at,
            )
            if slot_id is not None:
                count += 1
                notify_foremen(
                    cursor, f"Foreman coverage needed on {work_date:%m-%d-%Y}. "
                    f"Open the coverage board (job #{slot_id}).",
                )
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (username, "foreman_report_off", f"{start_date} through {end_date}; {count} jobs"),
        )
        return count


def overtime_totals(cursor: psycopg.Cursor) -> list[dict]:
    cursor.execute(
        """
        SELECT u.employee_number, u.name,
            COALESCE(SUM(l.hours) FILTER (WHERE o.status='accepted'), 0) AS hours,
            COALESCE(SUM(l.hours) FILTER (
                WHERE o.status='accepted' AND s.work_date>=CURRENT_DATE
            ), 0) AS scheduled_hours
        FROM overtime.users u
        LEFT JOIN overtime.coverage_overtime_ledger l
            ON l.employee_number=u.employee_number AND l.outcome='accepted'
            AND l.created_at>COALESCE(
                (SELECT MAX(created_at) FROM overtime.coverage_balance_resets),
                '-infinity'::timestamptz)
        LEFT JOIN overtime.coverage_offers o ON o.id=l.offer_id
        LEFT JOIN overtime.coverage_slots s ON s.id=o.slot_id
        WHERE u.craft='Foremen' AND u.is_active
        GROUP BY u.employee_number, u.name
        """
    )
    return rank_foremen(rows(cursor))


def rank_foremen(candidates: list[dict]) -> list[dict]:
    return sorted(candidates, key=lambda person: (
        Decimal(str(person["hours"])), int(person["employee_number"]),
    ))


def preferred_foremen(candidates: list[dict]) -> tuple[list[str], str | None]:
    interested = [person for person in rank_foremen(candidates)
                  if person["interested"] and person["eligible"]]
    if not interested:
        return [], None
    lowest = interested[0]["hours"]
    tied = [person for person in interested if person["hours"] == lowest]
    return [min(tied, key=lambda person: int(person["employee_number"]))["employee_number"]], None


def candidates_for_slot(cursor: psycopg.Cursor, slot: dict) -> list[dict]:
    interval = shift_interval(slot["work_date"], slot["shift"])
    candidates = overtime_totals(cursor)
    for person in candidates:
        employee_number = person["employee_number"]
        cursor.execute(
            """
            SELECT EXISTS(SELECT 1 FROM overtime.user_accounts
                          WHERE employee_number=%s AND is_active),
                   EXISTS(SELECT 1 FROM overtime.foreman_interests
                          WHERE slot_id=%s AND employee_number=%s AND status IN ('waiting','active')),
                   EXISTS(SELECT 1 FROM overtime.requests
                          WHERE employee_number=%s AND request_type='overtime'
                            AND status<>'rejected' AND shift=%s
                            AND availability_day=%s AND request_date<=%s
                            AND (request_date=%s OR repeats_weekly))
            """,
            (employee_number, slot["id"], employee_number, employee_number, slot["shift"],
             slot["work_date"].strftime("%A"), slot["work_date"], slot["work_date"]),
        )
        active_account, person["interested"], person["available"] = cursor.fetchone()
        reason = None
        if not active_account:
            reason = "No active account"
        elif employee_number == slot["employee_number"]:
            reason = "Own time off"
        # Include adjacent dates to catch regular overnight shifts and absences.
        for offset in (-1, 0, 1):
            work_date = slot["work_date"] + timedelta(days=offset)
            employee, shift = employee_schedule(cursor, employee_number, work_date)
            cursor.execute(
                """
                SELECT EXISTS(
                    SELECT 1 FROM overtime.requests
                    WHERE employee_number=%s AND request_type='report_off'
                        AND status<>'rejected' AND request_date=%s
                ) OR EXISTS(
                    SELECT 1 FROM overtime.coverage_absences
                    WHERE employee_number=%s AND status='active'
                        AND %s BETWEEN start_date AND end_date
                )
                """,
                (employee_number, work_date, employee_number, work_date),
            )
            absent = cursor.fetchone()[0]
            day_interval = (datetime.combine(work_date, datetime.min.time()),
                            datetime.combine(work_date + timedelta(days=1), datetime.min.time()))
            if absent and intervals_overlap(interval, day_interval):
                reason = reason or "Reported time off"
            if not absent and shift is not None:
                if shift not in SHIFT_TIMES or (employee["job_symbol"] or "")[-2:] not in DAY_OFF_CODES:
                    reason = reason or "Regular schedule is incomplete"
                elif intervals_overlap(interval, shift_interval(work_date, shift)):
                    reason = reason or "Overlaps regular shift"
        cursor.execute(
            """
            SELECT s.work_date, s.shift FROM overtime.coverage_offers o
            JOIN overtime.coverage_slots s ON s.id=o.slot_id
            WHERE o.employee_number=%s AND o.status='accepted' AND s.status='covered'
                AND s.id<>%s AND s.work_date BETWEEN %s AND %s
            """,
            (employee_number, slot["id"], slot["work_date"] - timedelta(days=1),
             slot["work_date"] + timedelta(days=1)),
        )
        if any(intervals_overlap(interval, shift_interval(day, shift))
               for day, shift in cursor.fetchall()):
            reason = reason or "Overlaps confirmed coverage"
        person["eligible"] = reason is None
        person["reason"] = reason
    return candidates


def open_slot(cursor: psycopg.Cursor, slot_id: int) -> dict:
    cursor.execute(
        "SELECT id, employee_number, work_date, shift, status FROM overtime.coverage_slots "
        "WHERE id=%s AND craft='Foremen' FOR UPDATE",
        (slot_id,),
    )
    found = rows(cursor)
    if not found or found[0]["status"] not in ("blanked", "offered"):
        raise ValueError("This job is no longer open. Refresh the board.")
    slot = found[0]
    if slot_start(slot, report_timezone(cursor)) <= datetime.now(timezone.utc):
        raise ValueError("This shift has already started. Its unfilled status remains visible.")
    return slot


def set_interest(database_url: str, *, username: str, slot_id: int, interested: bool) -> None:
    with board_transaction(database_url, username) as (cursor, employee_number):
        slot = open_slot(cursor, slot_id)
        advance_confirmation(cursor, slot, datetime.now(timezone.utc))
        if interested:
            cursor.execute(
                "SELECT status FROM overtime.foreman_interests WHERE slot_id=%s AND employee_number=%s",
                (slot_id, employee_number),
            )
            prior = cursor.fetchone()
            if prior and prior[0] in ("expired", "passed"):
                raise ValueError("You have already passed or missed your window and are skipped for this job.")
            person = next(person for person in candidates_for_slot(cursor, slot)
                          if person["employee_number"] == employee_number)
            if not person["eligible"]:
                raise ValueError(f"You cannot cover this job: {person['reason']}.")
            cursor.execute(
                """
                INSERT INTO overtime.foreman_interests (slot_id, employee_number)
                VALUES (%s, %s) ON CONFLICT DO NOTHING
                """,
                (slot_id, employee_number),
            )
        else:
            cursor.execute(
                "UPDATE overtime.foreman_interests SET status='passed' "
                "WHERE slot_id=%s AND employee_number=%s AND status IN ('waiting','active')",
                (slot_id, employee_number),
            )
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (username, "foreman_interest_changed", f"job #{slot_id}; interested={interested}"),
        )
        advance_confirmation(cursor, slot, datetime.now(timezone.utc))


def confirm_coverage(database_url: str, *, username: str, slot_id: int) -> None:
    with board_transaction(database_url, username) as (cursor, employee_number):
        slot = open_slot(cursor, slot_id)
        candidates = candidates_for_slot(cursor, slot)
        active = advance_confirmation(cursor, slot, datetime.now(timezone.utc))
        if active is None or employee_number != active["employee_number"]:
            raise ValueError("Only the preferred foreman with an active confirmation window can confirm.")
        hours = Decimal(str((shift_interval(slot["work_date"], slot["shift"])[1]
                             - shift_interval(slot["work_date"], slot["shift"])[0]).total_seconds())) / 3600
        cursor.execute(
            """
            INSERT INTO overtime.coverage_offers
                (slot_id, employee_number, offered_by, offer_source,
                 status, scheduled_hours, responded_at)
            VALUES (%s, %s, %s, 'manual', 'accepted', %s, CURRENT_TIMESTAMP)
            RETURNING id
            """,
            (slot_id, employee_number, username, hours),
        )
        offer_id = cursor.fetchone()[0]
        cursor.execute(
            """
            INSERT INTO overtime.coverage_overtime_ledger (offer_id, employee_number, hours, outcome)
            VALUES (%s, %s, %s, 'accepted')
            """,
            (offer_id, employee_number, hours),
        )
        cursor.execute(
            """
            UPDATE overtime.coverage_slots SET status='covered', assigned_offer_id=%s,
                updated_at=CURRENT_TIMESTAMP WHERE id=%s
            """,
            (offer_id, slot_id),
        )
        name = next(person["name"] for person in candidates
                    if person["employee_number"] == employee_number)
        notify_foremen(cursor, f"Job #{slot_id} on {slot['work_date']:%m-%d-%Y} is covered by {name}.")
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (username, "foreman_coverage_confirmed", f"job #{slot_id}; {hours} credited hours"),
        )
        cursor.execute(
            "UPDATE overtime.foreman_interests SET status='confirmed' "
            "WHERE slot_id=%s AND employee_number=%s", (slot_id, employee_number),
        )


def save_availability(
    database_url: str, *, username: str, availability: dict[str, list[str]],
    repeats_weekly: bool, all_shifts: bool, notification_method: str,
) -> None:
    days = list(("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"))
    if notification_method not in ("Email", "Text", "Both"):
        raise ValueError("Select a valid contact method.")
    if any(day not in days or any(shift not in SHIFT_TIMES for shift in shifts)
           for day, shifts in availability.items()):
        raise ValueError("Select valid availability days and shifts.")
    if all_shifts:
        availability = {day: list(SHIFT_TIMES) for day in days}
        repeats_weekly = True
    with board_transaction(database_url, username) as (cursor, employee_number):
        today = datetime.now(report_timezone(cursor)).date()
        week_start = today - timedelta(days=(today.weekday() + 1) % 7)
        cursor.execute(
            """
            DELETE FROM overtime.requests WHERE employee_number=%s AND request_type='overtime'
                AND status<>'rejected' AND availability_day IS NOT NULL
                AND (COALESCE(repeats_weekly,FALSE) OR request_date>=%s)
            """,
            (employee_number, week_start),
        )
        for day, shifts in availability.items():
            work_date = week_start + timedelta(days=days.index(day))
            for shift in set(shifts):
                cursor.execute(
                    """
                    INSERT INTO overtime.requests
                        (employee_number, request_type, request_date, craft, shift, availability_day,
                         repeats_weekly, notification_method, status)
                    VALUES (%s, 'overtime', %s, 'Foremen', %s, %s, %s, %s, 'approved')
                    """,
                    (employee_number, work_date, shift, day, repeats_weekly, notification_method),
                )
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (username, "foreman_availability_saved", f"repeats_weekly={repeats_weekly}"),
        )


def save_information(
    database_url: str, *, username: str, name: str, phone: str, email: str,
    job_symbol: str, shift: str,
) -> None:
    import re

    if not name.strip():
        raise ValueError("Enter your name.")
    if not re.fullmatch(r"SMV-\d{2}-(SS|SM|MT|TW|WT|TF|FS)", job_symbol):
        raise ValueError("Enter a Foremen job symbol such as SMV-04-SS.")
    if shift not in SHIFT_TIMES:
        raise ValueError("Select a valid regular shift.")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Enter a valid email address.")
    with board_transaction(database_url, username) as (cursor, employee_number):
        cursor.execute(
            """
            UPDATE overtime.users SET name=%s, phone=%s, email=%s, job_symbol=%s,
                shift=%s WHERE employee_number=%s
            """,
            (name.strip(), phone.strip() or None, email.strip() or None,
             job_symbol, shift, employee_number),
        )
        cursor.execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (username, "foreman_information_saved", f"job={job_symbol}; shift={shift}"),
        )
