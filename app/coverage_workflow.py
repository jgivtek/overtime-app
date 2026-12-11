from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg


ROLE_VALUES = ("superuser", "admin", "user")
SHIFT_TIMES = {
    "6-2PM": (time(6), time(14)),
    "2-10PM": (time(14), time(22)),
    "10-6AM": (time(22), time(6)),
}
DAY_OFF_CODES = {
    "SS": {"Saturday", "Sunday"},
    "SM": {"Sunday", "Monday"},
    "MT": {"Monday", "Tuesday"},
    "TW": {"Tuesday", "Wednesday"},
    "WT": {"Wednesday", "Thursday"},
    "TF": {"Thursday", "Friday"},
    "FS": {"Friday", "Saturday"},
}


def shift_interval(work_date: date, shift: str) -> tuple[datetime, datetime]:
    try:
        start_time, end_time = SHIFT_TIMES[shift]
    except KeyError as error:
        raise ValueError(f"Unsupported work shift: {shift}") from error
    start = datetime.combine(work_date, start_time)
    end_date = work_date + timedelta(days=end_time <= start_time)
    return start, datetime.combine(end_date, end_time)


def intervals_overlap(
    first: tuple[datetime, datetime], second: tuple[datetime, datetime]
) -> bool:
    return first[0] < second[1] and second[0] < first[1]


def scheduled_shift(
    work_date: date,
    job_symbol: str | None,
    base_shift: str,
    overrides: dict[str, str] | None = None,
) -> str | None:
    weekdays_off = DAY_OFF_CODES.get((job_symbol or "")[-2:], set())
    if work_date.strftime("%A") in weekdays_off:
        return None
    return (overrides or {}).get(work_date.strftime("%A"), base_shift)


def eligible_for_slot(
    *,
    work_date: date,
    slot_shift: str,
    candidate_craft: str,
    slot_craft: str,
    job_symbol: str | None,
    base_shift: str,
    overrides: dict[str, str] | None = None,
    approved_absence: bool = False,
    available_by_preference: bool = True,
    conflicting_intervals: tuple[tuple[datetime, datetime], ...] = (),
    electrician: bool = False,
    electrician_work_intervals: tuple[tuple[datetime, datetime], ...] = (),
) -> tuple[bool, str | None]:
    if candidate_craft != slot_craft:
        return False, "Different craft"
    if not available_by_preference:
        return False, "Not marked available for this shift"
    if approved_absence:
        return False, "Approved absence"
    candidate_shift = scheduled_shift(
        work_date, job_symbol, base_shift, overrides
    )
    slot_interval = shift_interval(work_date, slot_shift)
    if candidate_shift:
        regular_interval = shift_interval(work_date, candidate_shift)
        if intervals_overlap(slot_interval, regular_interval):
            return False, "Overlaps regular shift"
    if any(intervals_overlap(slot_interval, interval) for interval in conflicting_intervals):
        return False, "Overlaps another offer or assignment"
    if electrician and electrician_rest_violation(
        slot_interval, electrician_work_intervals
    ):
        return False, "Electrician 12-hour limit or 10-hour rest requirement"
    return True, None


def electrician_rest_violation(
    proposed: tuple[datetime, datetime],
    existing: tuple[tuple[datetime, datetime], ...],
) -> bool:
    intervals = sorted((*existing, proposed))
    rest_required = timedelta(hours=10)
    maximum_continuous_work = timedelta(hours=12)
    work_since_rest = timedelta(0)
    previous_end = None
    for start, end in intervals:
        if previous_end is None:
            work_since_rest = end - start
        else:
            gap = start - previous_end
            if gap < timedelta(0):
                return True
            if gap >= rest_required:
                work_since_rest = end - start
            else:
                if work_since_rest >= maximum_continuous_work:
                    return True
                work_since_rest += end - start
        if work_since_rest > maximum_continuous_work:
            return True
        previous_end = end
    return False


def consecutive_workdays_before(
    cursor: psycopg.Cursor, employee_number: str, work_date: date
) -> tuple[int, date | None]:
    streak = 0
    first_work_date = None
    offset = 1
    while True:
        if offset >= work_date.toordinal():
            break
        previous_date = work_date - timedelta(days=offset)
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM overtime.requests
                WHERE employee_number=%s AND request_type='report_off'
                  AND status='approved' AND request_date=%s
            ) OR EXISTS (
                SELECT 1 FROM overtime.coverage_absences
                WHERE employee_number=%s AND status='active'
                  AND %s BETWEEN start_date AND end_date
            )
            """,
            (
                employee_number,
                previous_date,
                employee_number,
                previous_date,
            ),
        )
        absent = cursor.fetchone()[0]
        employee, scheduled = employee_schedule(
            cursor, employee_number, previous_date
        )
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM overtime.coverage_overtime_ledger AS l
                JOIN overtime.coverage_offers AS o ON o.id=l.offer_id
                JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
                WHERE l.employee_number=%s
                  AND s.work_date=%s
                  AND l.outcome='accepted'
                  AND o.status='accepted'
            )
            """,
            (employee_number, previous_date),
        )
        accepted_overtime = cursor.fetchone()[0]
        worked = accepted_overtime or (scheduled is not None and not absent)
        if not worked:
            break
        streak += 1
        first_work_date = previous_date
        if previous_date == date.min:
            break
        offset += 1
    return streak, first_work_date


def requires_gf_six_day_approval(
    cursor: psycopg.Cursor, employee_number: str, slot_id: int, work_date: date
) -> str:
    streak, first_work_date = consecutive_workdays_before(
        cursor, employee_number, work_date
    )
    if streak < 6:
        return "not_required"
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM overtime.coverage_approvals AS approval
            WHERE approval.slot_id=%s
              AND approval.employee_number=%s
              AND approval.approval_type='over_six_days'
        ), EXISTS (
            SELECT 1
            FROM overtime.coverage_approvals AS approval
            JOIN overtime.coverage_slots AS prior
              ON prior.id=approval.slot_id
            WHERE approval.employee_number=%s
              AND approval.approval_type='over_six_days'
              AND prior.work_date BETWEEN %s AND %s
        )
        """,
        (
            slot_id,
            employee_number,
            employee_number,
            first_work_date,
            work_date - timedelta(days=1),
        ),
    )
    approved_here, approved_in_streak = cursor.fetchone()
    if approved_here:
        return "approved"
    if approved_in_streak:
        return "exception_already_used"
    return "approval_required"


def electrician_work_intervals(
    cursor: psycopg.Cursor, employee_number: str, work_date: date
) -> tuple[tuple[datetime, datetime], ...]:
    intervals = []
    for offset in (-1, 0, 1):
        scheduled_date = work_date + timedelta(days=offset)
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM overtime.requests
                WHERE employee_number=%s AND request_type='report_off'
                  AND status='approved' AND request_date=%s
            ) OR EXISTS (
                SELECT 1 FROM overtime.coverage_absences
                WHERE employee_number=%s AND status='active'
                  AND %s BETWEEN start_date AND end_date
            )
            """,
            (
                employee_number,
                scheduled_date,
                employee_number,
                scheduled_date,
            ),
        )
        absent = cursor.fetchone()[0]
        employee, shift = employee_schedule(cursor, employee_number, scheduled_date)
        if shift is not None and not absent:
            intervals.append(shift_interval(scheduled_date, shift))
    cursor.execute(
        """
        SELECT s.work_date, s.shift
        FROM overtime.coverage_overtime_ledger AS l
        JOIN overtime.coverage_offers AS o ON o.id=l.offer_id
        JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
        WHERE l.employee_number=%s AND l.outcome='accepted'
          AND o.status='accepted'
          AND s.work_date BETWEEN %s AND %s
        """,
        (
            employee_number,
            work_date - timedelta(days=1),
            work_date + timedelta(days=1),
        ),
    )
    intervals.extend(
        shift_interval(assigned_date, shift)
        for assigned_date, shift in cursor.fetchall()
    )
    return tuple(intervals)


def rank_candidates(candidates: list[dict]) -> list[dict]:
    return sorted(
        candidates,
        key=lambda candidate: (
            Decimal(str(candidate.get("hours", 0))),
            (
                0,
                int(candidate["employee_number"]),
            )
            if str(candidate["employee_number"]).isdigit()
            else (1, str(candidate["employee_number"]).casefold()),
        ),
    )


def ensure_coverage_schema(database_url: str) -> None:
    statements = (
        """
        DO $$
        BEGIN
            ALTER TABLE overtime.users
                DROP CONSTRAINT IF EXISTS users_registration_role_check;
            ALTER TABLE overtime.user_accounts
                DROP CONSTRAINT IF EXISTS user_accounts_role_check;
            UPDATE overtime.users SET registration_role='user'
                WHERE registration_role='gf';
            UPDATE overtime.user_accounts SET role='user' WHERE role='gf';
            ALTER TABLE overtime.users
                ADD CONSTRAINT users_registration_role_check
                CHECK (registration_role IN ('superuser', 'admin', 'user'));
            ALTER TABLE overtime.user_accounts
                ADD CONSTRAINT user_accounts_role_check
                CHECK (role IN ('superuser', 'admin', 'user'));
        END
        $$
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_absences (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            employee_number TEXT NOT NULL
                REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
            created_by TEXT NOT NULL
                REFERENCES overtime.user_accounts(username),
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            reason TEXT NOT NULL,
            admin_note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'cancelled')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (end_date >= start_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_absence_history (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            absence_id BIGINT NOT NULL
                REFERENCES overtime.coverage_absences(id) ON DELETE RESTRICT,
            changed_by TEXT NOT NULL
                REFERENCES overtime.user_accounts(username),
            action TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_slots (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            absence_id BIGINT NOT NULL
                REFERENCES overtime.coverage_absences(id) ON DELETE RESTRICT,
            employee_number TEXT NOT NULL
                REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
            work_date DATE NOT NULL,
            job_symbol TEXT NOT NULL,
            craft TEXT NOT NULL,
            shift TEXT NOT NULL CHECK (shift IN ('6-2PM', '2-10PM', '10-6AM')),
            status TEXT NOT NULL DEFAULT 'blanked'
                CHECK (status IN ('blanked', 'offered', 'covered', 'cancelled')),
            assigned_offer_id BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (absence_id, work_date)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_offers (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            slot_id BIGINT NOT NULL
                REFERENCES overtime.coverage_slots(id) ON DELETE RESTRICT,
            employee_number TEXT NOT NULL
                REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
            offered_by TEXT
                REFERENCES overtime.user_accounts(username),
            offer_source TEXT NOT NULL DEFAULT 'manual'
                CHECK (offer_source IN ('manual', 'automatic', 'emergency')),
            status TEXT NOT NULL DEFAULT 'offered'
                CHECK (status IN (
                    'offered', 'accepted', 'declined',
                    'cancelled_before_acceptance',
                    'cancelled_after_acceptance', 'no_show'
                )),
            scheduled_hours NUMERIC(5,2) NOT NULL CHECK (scheduled_hours > 0),
            offered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            responded_at TIMESTAMPTZ,
            UNIQUE (slot_id, id)
        )
        """,
        """
        ALTER TABLE overtime.coverage_offers
        ALTER COLUMN offered_by DROP NOT NULL
        """,
        """
        ALTER TABLE overtime.coverage_offers
        ADD COLUMN IF NOT EXISTS offer_source TEXT NOT NULL DEFAULT 'manual'
        """,
        """
        DO $$
        BEGIN
            ALTER TABLE overtime.coverage_offers
                DROP CONSTRAINT IF EXISTS coverage_offers_offer_source_check;
            ALTER TABLE overtime.coverage_offers
                ADD CONSTRAINT coverage_offers_offer_source_check
                CHECK (offer_source IN ('manual', 'automatic', 'emergency'));
        END
        $$
        """,
        "DROP INDEX IF EXISTS overtime.coverage_one_open_offer_per_slot",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS coverage_one_open_offer_per_candidate
        ON overtime.coverage_offers(slot_id, employee_number)
        WHERE status IN ('offered', 'accepted')
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_overtime_ledger (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            offer_id BIGINT NOT NULL UNIQUE
                REFERENCES overtime.coverage_offers(id) ON DELETE RESTRICT,
            employee_number TEXT NOT NULL
                REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
            hours NUMERIC(5,2) NOT NULL CHECK (hours > 0),
            outcome TEXT NOT NULL
                CHECK (outcome IN ('accepted', 'declined')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_balance_resets (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            reset_by TEXT NOT NULL
                REFERENCES overtime.user_accounts(username),
            note TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_approvals (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            slot_id BIGINT NOT NULL
                REFERENCES overtime.coverage_slots(id) ON DELETE RESTRICT,
            employee_number TEXT NOT NULL
                REFERENCES overtime.users(employee_number) ON UPDATE CASCADE,
            approved_by TEXT NOT NULL
                REFERENCES overtime.user_accounts(username),
            approval_type TEXT NOT NULL
                CHECK (approval_type IN ('over_six_days', 'electrician_exception')),
            note TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        ALTER TABLE overtime.coverage_approvals
        ADD COLUMN IF NOT EXISTS employee_number TEXT
            REFERENCES overtime.users(employee_number) ON UPDATE CASCADE
        """,
        """
        UPDATE overtime.coverage_approvals AS approval
        SET employee_number=slot.employee_number
        FROM overtime.coverage_slots AS slot
        WHERE approval.slot_id=slot.id
          AND approval.employee_number IS NULL
        """,
        """
        ALTER TABLE overtime.coverage_approvals
        ALTER COLUMN employee_number SET NOT NULL
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_notifications (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            username TEXT NOT NULL
                REFERENCES overtime.user_accounts(username) ON DELETE CASCADE,
            message TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            read_at TIMESTAMPTZ
        )
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema='overtime'
                  AND table_name='coverage_notifications'
                  AND column_name='emailed_at'
            ) THEN
                ALTER TABLE overtime.coverage_notifications
                    ADD COLUMN emailed_at TIMESTAMPTZ;
                UPDATE overtime.coverage_notifications SET emailed_at=CURRENT_TIMESTAMP;
            END IF;
        END
        $$
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_config (
            config_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (config_id = 1),
            shared_email TEXT NOT NULL DEFAULT '',
            emergency_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            automatic_fallback_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            admin_timeout_minutes INTEGER CHECK (admin_timeout_minutes > 0),
            automatic_fallback_enabled_at TIMESTAMPTZ,
            report_timezone TEXT NOT NULL DEFAULT '',
            updated_by TEXT REFERENCES overtime.user_accounts(username),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (
                NOT automatic_fallback_enabled OR admin_timeout_minutes IS NOT NULL
            )
        )
        """,
        """
        ALTER TABLE overtime.coverage_config
        ADD COLUMN IF NOT EXISTS automatic_fallback_enabled_at TIMESTAMPTZ
        """,
        """
        UPDATE overtime.coverage_config
        SET automatic_fallback_enabled_at=updated_at
        WHERE automatic_fallback_enabled
          AND automatic_fallback_enabled_at IS NULL
        """,
        """
        DO $$
        BEGIN
            ALTER TABLE overtime.coverage_config
                DROP CONSTRAINT IF EXISTS coverage_config_fallback_activation_check;
            ALTER TABLE overtime.coverage_config
                ADD CONSTRAINT coverage_config_fallback_activation_check
                CHECK (
                    NOT automatic_fallback_enabled OR (
                        admin_timeout_minutes IS NOT NULL
                        AND automatic_fallback_enabled_at IS NOT NULL
                    )
                );
        END
        $$
        """,
        """
        INSERT INTO overtime.coverage_config (config_id)
        VALUES (1)
        ON CONFLICT (config_id) DO NOTHING
        """,
        """
        ALTER TABLE overtime.coverage_config
            ADD COLUMN IF NOT EXISTS availability_auto_review BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS availability_auto_review_by TEXT
                REFERENCES overtime.user_accounts(username)
        """,
        """
        CREATE OR REPLACE FUNCTION overtime.auto_review_availability()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            reviewer TEXT;
        BEGIN
            IF NEW.request_type = 'overtime' AND NEW.status = 'pending' THEN
                SELECT availability_auto_review_by INTO reviewer
                FROM overtime.coverage_config
                WHERE config_id=1 AND availability_auto_review;
                IF reviewer IS NOT NULL THEN
                    UPDATE overtime.requests
                    SET status='approved', reviewed_by=reviewer,
                        reviewed_at=CURRENT_TIMESTAMP
                    WHERE id=NEW.id;
                    INSERT INTO overtime.audit_log (actor, event, detail)
                    VALUES (reviewer, 'availability_auto_reviewed',
                            json_build_object('request_id', NEW.id, 'automatic', TRUE)::text);
                END IF;
            END IF;
            RETURN NEW;
        END
        $$
        """,
        """
        CREATE OR REPLACE TRIGGER auto_review_availability
        AFTER INSERT ON overtime.requests
        FOR EACH ROW EXECUTE FUNCTION overtime.auto_review_availability()
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_email_outbox (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            recipient TEXT NOT NULL,
            reply_to TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            sent_at TIMESTAMPTZ,
            last_error TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_email_deliveries (
            delivery_key TEXT PRIMARY KEY,
            delivered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.coverage_automatic_approvals (
            slot_id BIGINT NOT NULL
                REFERENCES overtime.coverage_slots(id) ON DELETE RESTRICT,
            created_by TEXT NOT NULL
                REFERENCES overtime.user_accounts(username),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (slot_id, created_by)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS overtime.extra_staffing_requests (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            requested_by TEXT NOT NULL CHECK (btrim(requested_by) <> ''),
            reason TEXT NOT NULL CHECK (btrim(reason) <> ''),
            created_by TEXT NOT NULL REFERENCES overtime.user_accounts(username),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        ALTER TABLE overtime.coverage_slots
            ALTER COLUMN absence_id DROP NOT NULL,
            ALTER COLUMN employee_number DROP NOT NULL,
            ALTER COLUMN job_symbol DROP NOT NULL,
            ADD COLUMN IF NOT EXISTS extra_request_id BIGINT
                REFERENCES overtime.extra_staffing_requests(id) ON DELETE RESTRICT
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid='overtime.coverage_slots'::regclass
                  AND conname='coverage_slots_request_kind_check'
            ) THEN
                ALTER TABLE overtime.coverage_slots
                ADD CONSTRAINT coverage_slots_request_kind_check CHECK (
                    (extra_request_id IS NULL AND absence_id IS NOT NULL
                     AND employee_number IS NOT NULL AND job_symbol IS NOT NULL)
                    OR
                    (extra_request_id IS NOT NULL AND absence_id IS NULL
                     AND employee_number IS NULL AND job_symbol IS NULL)
                );
            END IF;
        END
        $$
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS coverage_slot_per_extra_request
        ON overtime.coverage_slots(extra_request_id)
        WHERE extra_request_id IS NOT NULL
        """,
    )
    schema_checksum = hashlib.sha256("\n".join(statements).encode("utf-8")).hexdigest()
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("overtime.coverage_schema_migrations",),
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS overtime.coverage_schema_migrations (
                    checksum TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cursor.execute(
                "SELECT 1 FROM overtime.coverage_schema_migrations WHERE checksum=%s",
                (schema_checksum,),
            )
            if cursor.fetchone() is not None:
                return
            for statement in statements:
                cursor.execute(statement)
            cursor.execute(
                "INSERT INTO overtime.coverage_schema_migrations (checksum) VALUES (%s)",
                (schema_checksum,),
            )


def insert_notification(
    cursor: psycopg.Cursor, username: str, message: str
) -> None:
    cursor.execute(
        """
        INSERT INTO overtime.coverage_notifications (username, message)
        VALUES (%s, %s)
        """,
        (username, message),
    )


def notify_craft_admins(cursor: psycopg.Cursor, craft: str, message: str) -> None:
    cursor.execute(
        """
        SELECT DISTINCT cc.coordinator_username
        FROM overtime.craft_coordinators AS cc
        JOIN overtime.user_accounts AS a
          ON a.username = cc.coordinator_username
        WHERE cc.craft_name=%s AND a.role='admin' AND a.is_active
        """,
        (craft,),
    )
    admins = cursor.fetchall()
    if not admins:
        cursor.execute(
            """
            SELECT username FROM overtime.user_accounts
            WHERE role='admin' AND is_active
            """
        )
        admins = cursor.fetchall()
    for (username,) in admins:
        insert_notification(cursor, username, message)


def employee_schedule(
    cursor: psycopg.Cursor, employee_number: str, work_date: date
) -> tuple[dict, str | None]:
    cursor.execute(
        """
        SELECT employee_number, name, craft, shift, job_symbol
        FROM overtime.users
        WHERE employee_number=%s AND is_active
        """,
        (employee_number,),
    )
    row = cursor.fetchone()
    if row is None:
        raise ValueError("The selected employee is inactive or no longer exists.")
    employee = dict(
        zip(("employee_number", "name", "craft", "shift", "job_symbol"), row)
    )
    cursor.execute(
        """
        SELECT weekday, shift
        FROM overtime.employee_shift_overrides
        WHERE employee_number=%s
        """,
        (employee_number,),
    )
    overrides = dict(cursor.fetchall())
    return employee, scheduled_shift(
        work_date, employee["job_symbol"], employee["shift"], overrides
    )


def create_extra_staffing_request(
    database_url: str,
    *,
    created_by: str,
    requested_by: str,
    reason: str,
    craft: str,
    work_date: date,
    shift: str,
) -> int:
    if not requested_by.strip() or not reason.strip():
        raise ValueError("Enter who is requesting the extra and why it is needed.")
    if not isinstance(work_date, date) or work_date < date.today():
        raise ValueError("Choose today or a future date.")
    shift_interval(work_date, shift)
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT role FROM overtime.user_accounts "
                "WHERE username=%s AND is_active FOR UPDATE",
                (created_by,),
            )
            actor = cursor.fetchone()
            if actor is None or actor[0] not in ("admin", "superuser"):
                raise PermissionError("Only an active Admin or Supervisor can request an extra.")
            cursor.execute(
                "SELECT 1 FROM overtime.crafts WHERE craft_name=%s", (craft,)
            )
            if cursor.fetchone() is None:
                raise ValueError("Select a valid craft.")
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE coordinator_username=%s
                      AND (craft_name=%s OR craft_name='Foremen')
                    """,
                    (created_by, craft),
                )
                if cursor.fetchone() is None:
                    raise PermissionError("You may request extras only for your assigned crafts.")
            cursor.execute(
                """
                INSERT INTO overtime.extra_staffing_requests
                    (requested_by, reason, created_by)
                VALUES (%s, %s, %s) RETURNING id
                """,
                (requested_by.strip(), reason.strip(), created_by),
            )
            extra_id = cursor.fetchone()[0]
            cursor.execute(
                """
                INSERT INTO overtime.coverage_slots
                    (extra_request_id, work_date, craft, shift)
                VALUES (%s, %s, %s, %s) RETURNING id
                """,
                (extra_id, work_date, craft, shift),
            )
            slot_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
                (
                    created_by, "extra_staffing_requested",
                    json.dumps({"extra_request_id": extra_id, "slot_id": slot_id}),
                ),
            )
            notify_craft_admins(
                cursor, craft,
                f"Extra {craft} employee requested for {work_date:%m-%d-%Y}, "
                f"{shift}. Requested by {requested_by.strip()}: {reason.strip()}",
            )
            return slot_id


def create_gf_absence(
    database_url: str,
    *,
    employee_number: str,
    created_by: str,
    start_date: date,
    end_date: date,
    reason: str,
    admin_note: str,
) -> int:
    if end_date < start_date:
        raise ValueError("End date must be on or after start date.")
    if not reason.strip():
        raise ValueError("Enter an absence reason.")
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT role, is_active FROM overtime.user_accounts
                WHERE username=%s FOR UPDATE
                """,
                (created_by,),
            )
            actor = cursor.fetchone()
            if (
                actor is None
                or actor[0] not in ("superuser", "admin")
                or not actor[1]
            ):
                raise PermissionError("Only an active Admin or Supervisor can assign an absence.")
            cursor.execute(
                """
                SELECT is_active, craft FROM overtime.users
                WHERE employee_number=%s FOR UPDATE
                """,
                (employee_number,),
            )
            employee = cursor.fetchone()
            if employee is None or not employee[0]:
                raise ValueError("The selected employee is inactive or unavailable.")
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE (craft_name=%s OR craft_name='Foremen')
                      AND coordinator_username=%s
                    """,
                    (employee[1], created_by),
                )
                if cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins may assign absences only for their assigned crafts."
                    )
            cursor.execute(
                """
                SELECT 1 FROM overtime.coverage_absences
                WHERE employee_number=%s AND status='active'
                  AND start_date<=%s AND end_date>=%s
                LIMIT 1
                """,
                (employee_number, end_date, start_date),
            )
            if cursor.fetchone():
                raise ValueError(
                    "This employee already has an active assigned absence "
                    "overlapping those dates."
                )
            cursor.execute(
                """
                INSERT INTO overtime.coverage_absences
                    (employee_number, created_by, start_date, end_date, reason, admin_note)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    employee_number,
                    created_by,
                    start_date,
                    end_date,
                    reason.strip(),
                    admin_note.strip(),
                ),
            )
            absence_id = cursor.fetchone()[0]
            cursor.execute(
                """
                INSERT INTO overtime.coverage_absence_history
                    (absence_id, changed_by, action, details)
                VALUES (%s, %s, 'created', %s)
                """,
                (absence_id, created_by, "Supervisor-assigned absence"),
            )
            days = (end_date - start_date).days
            for offset in range(days + 1):
                work_date = start_date + timedelta(days=offset)
                employee, shift = employee_schedule(
                    cursor, employee_number, work_date
                )
                if shift is None:
                    continue
                cursor.execute(
                    """
                    INSERT INTO overtime.coverage_slots
                        (absence_id, employee_number, work_date,
                         job_symbol, craft, shift)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (absence_id, work_date) DO NOTHING
                    """,
                    (
                        absence_id,
                        employee_number,
                        work_date,
                        employee["job_symbol"],
                        employee["craft"],
                        shift,
                    ),
                )
            notify_craft_admins(
                cursor,
                employee["craft"],
                f"New assigned coverage need for {employee['name']} "
                f"on {start_date:%m-%d-%Y} through {end_date:%m-%d-%Y}.",
            )
            return absence_id


def set_availability_auto_review(
    database_url: str, *, enabled: bool, changed_by: str
) -> None:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT role, is_active FROM overtime.user_accounts "
                "WHERE username=%s FOR UPDATE",
                (changed_by,),
            )
            if cursor.fetchone() != ("superuser", True):
                raise PermissionError("Only an active Supervisor can change automatic review.")
            cursor.execute(
                """
                UPDATE overtime.coverage_config
                SET availability_auto_review=%s, availability_auto_review_by=%s
                WHERE config_id=1
                """,
                (enabled, changed_by),
            )
            if cursor.rowcount != 1:
                raise ValueError("Availability review settings are missing.")
            cursor.execute(
                "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
                (
                    changed_by, "availability_auto_review_changed",
                    json.dumps({"enabled": enabled}),
                ),
            )


def review_availability_requests(
    database_url: str, *, reviewed_by: str,
    start_date: date | None = None, end_date: date | None = None,
) -> int:
    if (start_date is None) != (end_date is None) or (
        start_date is not None and end_date is not None and start_date > end_date
    ):
        raise ValueError("Select a valid start and end date.")
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT role, is_active FROM overtime.user_accounts "
                "WHERE username=%s FOR UPDATE",
                (reviewed_by,),
            )
            actor = cursor.fetchone()
            if actor is None or not actor[1] or actor[0] not in ("superuser", "admin"):
                raise PermissionError("Only an active Supervisor or Admin can review availability.")
            cursor.execute(
                """
                UPDATE overtime.requests AS r
                SET status='approved', reviewed_by=%s, reviewed_at=CURRENT_TIMESTAMP
                FROM overtime.users AS u
                WHERE u.employee_number=r.employee_number
                  AND r.status='pending' AND r.request_type='overtime'
                  AND r.request_date BETWEEN COALESCE(%s::date, '-infinity'::date)
                                         AND COALESCE(%s::date, 'infinity'::date)
                  AND (%s OR EXISTS (
                      SELECT 1 FROM overtime.craft_coordinators AS cc
                      WHERE cc.craft_name=COALESCE(r.craft, u.craft)
                        AND cc.coordinator_username=%s
                  ))
                RETURNING r.id
                """,
                (reviewed_by, start_date, end_date, actor[0] == "superuser", reviewed_by),
            )
            request_ids = [row[0] for row in cursor.fetchall()]
            cursor.executemany(
                "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
                [
                    (reviewed_by, "availability_bulk_reviewed", json.dumps({"request_id": request_id}))
                    for request_id in request_ids
                ],
            )
            return len(request_ids)


def review_employee_request(
    database_url: str,
    *,
    request_id: int,
    reviewed_by: str,
    dismiss_reason: str | None = None,
) -> str:
    if dismiss_reason is not None and not dismiss_reason.strip():
        raise ValueError("Enter a reason for dismissing this duplicate or error.")
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT role, is_active FROM overtime.user_accounts "
                "WHERE username=%s FOR UPDATE",
                (reviewed_by,),
            )
            actor = cursor.fetchone()
            if actor is None or not actor[1] or actor[0] not in ("superuser", "admin"):
                raise PermissionError("Only an active Supervisor or Admin can review requests.")
            cursor.execute(
                """
                SELECT employee_number, request_type, request_date, reason, status, craft
                FROM overtime.requests WHERE id=%s FOR UPDATE
                """,
                (request_id,),
            )
            request = cursor.fetchone()
            if request is None or request[4] != "pending":
                raise ValueError("This request is no longer pending. Refresh the list.")
            employee_number, request_type, work_date, reason, _ = request[:5]
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators AS cc
                    JOIN overtime.users AS u ON u.employee_number=%s
                    WHERE cc.craft_name=COALESCE(%s, u.craft)
                      AND cc.coordinator_username=%s
                    """,
                    (employee_number, request[5], reviewed_by),
                )
                if request_type != "overtime" or cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins can only review availability in their assigned crafts."
                    )
            cursor.execute(
                "SELECT employee_number FROM overtime.users "
                "WHERE employee_number=%s FOR UPDATE",
                (employee_number,),
            )
            if cursor.fetchone() is None:
                raise ValueError("This employee no longer exists.")
            message = "Overtime availability marked as reviewed."
            if request_type == "report_off":
                cursor.execute(
                    """
                    SELECT id FROM overtime.coverage_absences
                    WHERE employee_number=%s AND status='active'
                      AND %s BETWEEN start_date AND end_date
                    ORDER BY id LIMIT 1 FOR UPDATE
                    """,
                    (employee_number, work_date),
                )
                existing_absence = cursor.fetchone()
                if dismiss_reason is not None:
                    if existing_absence is not None:
                        raise ValueError(
                            "This date already has active coverage. Resolve the "
                            "coverage absence in Find Coverage before dismissing "
                            "a mistaken report; duplicate reports can instead "
                            "be acknowledged with Find coverage."
                        )
                else:
                    employee, shift = employee_schedule(cursor, employee_number, work_date)
                    if shift is None:
                        message = (
                            "Absence recorded. This is a scheduled day off, "
                            "so no coverage job is needed."
                        )
                    else:
                        if existing_absence is None:
                            cursor.execute(
                                """
                                INSERT INTO overtime.coverage_absences
                                    (employee_number, created_by, start_date, end_date,
                                     reason, admin_note)
                                VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
                                """,
                                (
                                    employee_number, reviewed_by, work_date, work_date,
                                    reason or "Reported off", f"Employee request #{request_id}",
                                ),
                            )
                            absence_id = cursor.fetchone()[0]
                            cursor.execute(
                                """
                                INSERT INTO overtime.coverage_absence_history
                                    (absence_id, changed_by, action, details)
                                VALUES (%s, %s, 'created', %s)
                                """,
                                (absence_id, reviewed_by, f"Employee request #{request_id}"),
                            )
                        else:
                            absence_id = existing_absence[0]
                        cursor.execute(
                            """
                            INSERT INTO overtime.coverage_slots
                                (absence_id, employee_number, work_date,
                                 job_symbol, craft, shift)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT (absence_id, work_date) DO NOTHING
                            """,
                            (
                                absence_id, employee_number, work_date,
                                employee["job_symbol"], employee["craft"], shift,
                            ),
                        )
                        message = "Absence recorded. Its job is available in Find Coverage."
                        if cursor.rowcount:
                            notify_craft_admins(
                                cursor, employee["craft"],
                                f"Coverage needed for {employee['name']} on {work_date:%m-%d-%Y}.",
                            )
            elif request_type != "overtime":
                raise ValueError("Unsupported employee request type.")
            dismissed = dismiss_reason is not None
            cursor.execute(
                """
                UPDATE overtime.requests
                SET status=%s, reviewed_by=%s, reviewed_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                ("rejected" if dismissed else "approved", reviewed_by, request_id),
            )
            cursor.execute(
                """
                INSERT INTO overtime.audit_log (actor, event, detail)
                VALUES (%s, %s, %s)
                """,
                (
                    reviewed_by,
                    "request_dismissed" if dismissed else "request_recorded",
                    json.dumps({"request_id": request_id, "reason": dismiss_reason}),
                ),
            )
            return "Duplicate/error dismissed and reason recorded." if dismissed else message


def cancel_gf_absence(
    database_url: str, *, absence_id: int, changed_by: str
) -> None:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT ca.employee_number, ca.status, u.name, u.craft,
                       ca.start_date, ca.end_date
                FROM overtime.coverage_absences AS ca
                JOIN overtime.users AS u ON u.employee_number=ca.employee_number
                WHERE ca.id=%s
                FOR UPDATE OF ca
                """,
                (absence_id,),
            )
            absence = cursor.fetchone()
            if absence is None or absence[1] != "active":
                raise ValueError("This absence is no longer active.")
            cursor.execute(
                """
                SELECT role FROM overtime.user_accounts
                WHERE username=%s AND is_active FOR UPDATE
                """,
                (changed_by,),
            )
            actor = cursor.fetchone()
            if actor is None or actor[0] not in ("superuser", "admin"):
                raise PermissionError("Only an Admin or Supervisor can cancel this absence.")
            employee_number, _, employee_name, craft, start_date, end_date = absence
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE (craft_name=%s OR craft_name='Foremen')
                      AND coordinator_username=%s
                    """,
                    (craft, changed_by),
                )
                if cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins may cancel absences only for their assigned crafts."
                    )
            cursor.execute(
                """
                SELECT o.employee_number, a.username, o.status
                FROM overtime.coverage_offers AS o
                JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
                LEFT JOIN overtime.user_accounts AS a
                  ON a.employee_number=o.employee_number
                WHERE s.absence_id=%s AND o.status IN ('offered', 'accepted')
                FOR UPDATE OF o
                """,
                (absence_id,),
            )
            offers = cursor.fetchall()
            cursor.execute(
                """
                UPDATE overtime.coverage_offers AS o
                SET status=CASE
                    WHEN o.status='accepted' THEN 'cancelled_after_acceptance'
                    ELSE 'cancelled_before_acceptance'
                END,
                responded_at=CURRENT_TIMESTAMP
                FROM overtime.coverage_slots AS s
                WHERE s.absence_id=%s AND o.slot_id=s.id
                  AND o.status IN ('offered', 'accepted')
                """,
                (absence_id,),
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_slots
                SET status='cancelled', assigned_offer_id=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE absence_id=%s AND status<>'cancelled'
                """,
                (absence_id,),
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_absences
                SET status='cancelled', updated_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (absence_id,),
            )
            cursor.execute(
                """
                INSERT INTO overtime.coverage_absence_history
                    (absence_id, changed_by, action, details)
                VALUES (%s, %s, 'cancelled', 'Coverage no longer needed')
                """,
                (absence_id, changed_by),
            )
            cursor.execute(
                """
                SELECT username FROM overtime.user_accounts
                WHERE employee_number=%s
                """,
                (employee_number,),
            )
            affected = cursor.fetchone()
            if affected:
                insert_notification(
                    cursor,
                    affected[0],
                    f"Your absence coverage request for {start_date:%m-%d-%Y} "
                    f"through {end_date:%m-%d-%Y} was cancelled.",
                )
            for _, username, status in offers:
                if username:
                    suffix = (
                        "Accepted hours remain in your overtime balance."
                        if status == "accepted"
                        else "The offer is no longer available."
                    )
                    insert_notification(
                        cursor,
                        username,
                        f"Coverage for {start_date:%m-%d-%Y} "
                        f"through {end_date:%m-%d-%Y} is no longer needed. {suffix}",
                    )
            notify_craft_admins(
                cursor,
                craft,
                f"Coverage for {employee_name} from {start_date:%m-%d-%Y} "
                f"through {end_date:%m-%d-%Y} was cancelled.",
            )


def candidate_conflicts(
    cursor: psycopg.Cursor, employee_number: str, slot_id: int, slot_interval
) -> tuple[tuple[datetime, datetime], ...]:
    cursor.execute(
        """
        SELECT s.work_date, s.shift
        FROM overtime.coverage_offers AS o
        JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
        WHERE o.employee_number=%s
          AND o.slot_id<>%s
          AND o.status IN ('offered', 'accepted')
          AND s.status IN ('offered', 'covered')
        """,
        (employee_number, slot_id),
    )
    intervals = []
    for work_date, shift in cursor.fetchall():
        interval = shift_interval(work_date, shift)
        if intervals_overlap(slot_interval, interval):
            intervals.append(interval)
    return tuple(intervals)


def eligible_candidates(database_url: str, slot_id: int) -> list[dict]:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT employee_number, work_date, craft, shift
                FROM overtime.coverage_slots
                WHERE id=%s AND status IN ('blanked', 'offered')
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot is None:
                return []
            _, work_date, slot_craft, slot_shift = slot
            slot_interval = shift_interval(work_date, slot_shift)
            cursor.execute(
                """
                SELECT u.employee_number, u.name, u.craft, u.shift, u.job_symbol,
                       a.username,
                       COALESCE((
                           SELECT SUM(l.hours)
                           FROM overtime.coverage_overtime_ledger AS l
                           WHERE l.employee_number=u.employee_number
                             AND l.created_at > COALESCE(
                                 (SELECT MAX(r.created_at)
                                  FROM overtime.coverage_balance_resets AS r),
                                 '-infinity'::timestamptz
                             )
                       ), 0) AS hours,
                       EXISTS (
                           SELECT 1
                           FROM overtime.requests AS r
                           WHERE r.employee_number=u.employee_number
                             AND r.request_type='report_off'
                             AND r.status<>'rejected'
                             AND r.request_date=%s
                       ) AS approved_absence,
                       EXISTS (
                           SELECT 1
                           FROM overtime.requests AS availability
                           WHERE availability.employee_number=u.employee_number
                             AND availability.request_type='overtime'
                             AND availability.status<>'rejected'
                             AND availability.shift=%s
                             AND availability.notification_method
                                 IN ('Email', 'Text', 'Both')
                             AND availability.availability_day=
                                 TO_CHAR(%s, 'FMDay')
                             AND availability.request_date<=%s
                             AND (
                                 availability.request_date=%s
                                 OR COALESCE(availability.repeats_weekly, FALSE)
                             )
                       ) AS available_by_preference
                FROM overtime.users AS u
                JOIN overtime.user_accounts AS a
                  ON a.employee_number=u.employee_number
                WHERE u.is_active AND a.is_active
                  AND u.craft=%s
                  AND a.role IN ('user', 'admin', 'superuser')
                  AND u.employee_number IS DISTINCT FROM %s
                ORDER BY u.employee_number
                """,
                (
                    work_date,
                    slot_shift,
                    work_date,
                    work_date,
                    work_date,
                    slot_craft,
                    slot[0],
                ),
            )
            columns = (
                "employee_number",
                "name",
                "craft",
                "shift",
                "job_symbol",
                "username",
                "hours",
                "approved_absence",
                "available_by_preference",
            )
            results = []
            for row in cursor.fetchall():
                candidate = dict(zip(columns, row))
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.coverage_offers
                    WHERE slot_id=%s AND employee_number=%s
                      AND status IN ('offered', 'accepted')
                    """,
                    (slot_id, candidate["employee_number"]),
                )
                if cursor.fetchone():
                    continue
                cursor.execute(
                    """
                    SELECT weekday, shift FROM overtime.employee_shift_overrides
                    WHERE employee_number=%s
                    """,
                    (candidate["employee_number"],),
                )
                overrides = dict(cursor.fetchall())
                conflicts = candidate_conflicts(
                    cursor, candidate["employee_number"], slot_id, slot_interval
                )
                approval_state = requires_gf_six_day_approval(
                    cursor,
                    candidate["employee_number"],
                    slot_id,
                    work_date,
                )
                if approval_state == "exception_already_used":
                    continue
                rest_intervals = (
                    electrician_work_intervals(
                        cursor, candidate["employee_number"], work_date
                    )
                    if slot_craft == "Electrician"
                    else ()
                )
                eligible, reason = eligible_for_slot(
                    work_date=work_date,
                    slot_shift=slot_shift,
                    candidate_craft=candidate["craft"],
                    slot_craft=slot_craft,
                    job_symbol=candidate["job_symbol"],
                    base_shift=candidate["shift"],
                    overrides=overrides,
                    approved_absence=candidate["approved_absence"],
                    available_by_preference=candidate[
                        "available_by_preference"
                    ],
                    conflicting_intervals=conflicts,
                    electrician=slot_craft == "Electrician",
                    electrician_work_intervals=rest_intervals,
                )
                if eligible:
                    candidate["gf_approval_state"] = approval_state
                    results.append(candidate)
            return rank_candidates(results)


def approve_over_six_day_exception(
    database_url: str,
    *,
    slot_id: int,
    employee_number: str,
    approved_by: str,
) -> None:
    candidate = next(
        (
            person
            for person in eligible_candidates(database_url, slot_id)
            if person["employee_number"] == employee_number
            and person["gf_approval_state"] == "approval_required"
        ),
        None,
    )
    if candidate is None:
        raise ValueError(
            "This employee is not eligible for a six-day exception on this slot."
        )
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.work_date, s.status
                FROM overtime.coverage_slots AS s
                WHERE s.id=%s FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot is None or slot[1] not in ("blanked", "offered"):
                raise ValueError("This coverage slot is no longer available.")
            cursor.execute(
                """
                SELECT role, is_active FROM overtime.user_accounts
                WHERE username=%s FOR UPDATE
                """,
                (approved_by,),
            )
            actor = cursor.fetchone()
            if actor is None or not actor[1] or actor[0] != "superuser":
                raise PermissionError(
                    "Only an active Supervisor can approve work beyond six days."
                )
            cursor.execute(
                "SELECT employee_number FROM overtime.user_accounts WHERE username=%s",
                (approved_by,),
            )
            actor_employee = cursor.fetchone()
            if actor_employee is not None and actor_employee[0] == employee_number:
                raise PermissionError(
                    "You cannot approve your own work beyond six consecutive days."
                )
            cursor.execute(
                """
                SELECT 1 FROM overtime.users
                WHERE employee_number=%s AND is_active
                FOR UPDATE
                """,
                (employee_number,),
            )
            if cursor.fetchone() is None:
                raise ValueError("The selected employee is inactive or unavailable.")
            decision = requires_gf_six_day_approval(
                cursor, employee_number, slot_id, slot[0]
            )
            if decision != "approval_required":
                raise ValueError(
                    "A six-day exception is not needed or has already been used "
                    "for this work stretch."
                )
            cursor.execute(
                """
                INSERT INTO overtime.coverage_approvals
                    (slot_id, employee_number, approved_by, approval_type, note)
                VALUES (%s, %s, %s, 'over_six_days', %s)
                """,
                (
                    slot_id,
                    employee_number,
                    approved_by,
                    "Single-instance exception beyond six consecutive workdays",
                ),
            )
            cursor.execute(
                """
                SELECT username FROM overtime.user_accounts
                WHERE employee_number=%s
                """,
                (employee_number,),
            )
            candidate = cursor.fetchone()
            if candidate:
                insert_notification(
                    cursor,
                    candidate[0],
                    f"A Supervisor approved this one-time coverage exception "
                    f"for {slot[0]:%m-%d-%Y}.",
                )


def slot_offer_description(cursor: psycopg.Cursor, slot_id: int) -> str:
    cursor.execute(
        """
        SELECT extra.requested_by, extra.reason
        FROM overtime.coverage_slots AS slot
        JOIN overtime.extra_staffing_requests AS extra ON extra.id=slot.extra_request_id
        WHERE slot.id=%s
        """,
        (slot_id,),
    )
    extra = cursor.fetchone()
    if extra is None:
        return "Coverage offer"
    return f"Extra staffing offer (requested by {extra[0]}): {extra[1]}"


def offer_coverage_slot(
    database_url: str,
    *,
    slot_id: int,
    employee_number: str,
    offered_by: str,
) -> int:
    eligible = eligible_candidates(database_url, slot_id)
    candidate = next(
        (
            person
            for person in eligible
            if person["employee_number"] == employee_number
        ),
        None,
    )
    if candidate is None:
        raise ValueError("That employee is not currently eligible for this slot.")
    if candidate["gf_approval_state"] == "approval_required":
        raise ValueError(
            "A Supervisor must approve the one-time exception beyond six "
            "consecutive workdays before you can offer this slot."
        )
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status FROM overtime.coverage_slots
                WHERE id=%s FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot is None or slot[0] not in ("blanked", "offered"):
                raise ValueError("This coverage slot is no longer available.")
            cursor.execute(
                """
                SELECT role, is_active FROM overtime.user_accounts
                WHERE username=%s FOR UPDATE
                """,
                (offered_by,),
            )
            actor = cursor.fetchone()
            if actor is None or not actor[1] or actor[0] not in (
                "admin",
                "superuser",
            ):
                raise PermissionError("You are not allowed to offer this coverage slot.")
            cursor.execute(
                """
                SELECT work_date, shift, craft
                FROM overtime.coverage_slots WHERE id=%s
                """,
                (slot_id,),
            )
            work_date, shift, craft = cursor.fetchone()
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE (craft_name=%s OR craft_name='Foremen')
                      AND coordinator_username=%s
                    """,
                    (craft, offered_by),
                )
                if cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins may offer coverage only for their assigned crafts."
                    )
            hours = Decimal("8.00")
            cursor.execute(
                """
                INSERT INTO overtime.coverage_offers
                    (slot_id, employee_number, offered_by, scheduled_hours)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (slot_id, employee_number, offered_by, hours),
            )
            offer_id = cursor.fetchone()[0]
            cursor.execute(
                """
                UPDATE overtime.coverage_slots
                SET status='offered', updated_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (slot_id,),
            )
            cursor.execute(
                "SELECT name FROM overtime.users WHERE employee_number=%s",
                (candidate["employee_number"],),
            )
            candidate_name = cursor.fetchone()[0]
            description = slot_offer_description(cursor, slot_id)
            insert_notification(
                cursor,
                candidate["username"],
                f"{description} for {work_date:%m-%d-%Y}, "
                f"{shift}. Respond in Available overtime.",
            )
            notify_craft_admins(
                cursor,
                craft,
                f"Coverage offer sent for {work_date:%m-%d-%Y}, {shift} "
                f"to {candidate_name}.",
            )
            return offer_id


def broadcast_coverage_slot(
    database_url: str, *, slot_id: int, broadcast_by: str
) -> int:
    candidates = [
        candidate
        for candidate in eligible_candidates(database_url, slot_id)
        if candidate["gf_approval_state"] != "approval_required"
    ]
    if not candidates:
        return 0
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.status, s.work_date, s.shift, s.craft
                FROM overtime.coverage_slots AS s
                WHERE s.id=%s FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot is None or slot[0] not in ("blanked", "offered"):
                raise ValueError("This coverage slot is no longer available.")
            _, work_date, shift, craft = slot
            cursor.execute(
                """
                SELECT emergency_enabled
                FROM overtime.coverage_config
                WHERE config_id=1
                """
            )
            config = cursor.fetchone()
            if config is None or not config[0]:
                raise PermissionError("Emergency offers are disabled by the Supervisor.")
            cursor.execute(
                """
                SELECT role, is_active FROM overtime.user_accounts
                WHERE username=%s FOR UPDATE
                """,
                (broadcast_by,),
            )
            actor = cursor.fetchone()
            if actor is None or not actor[1] or actor[0] not in (
                "admin",
                "superuser",
            ):
                raise PermissionError("You are not allowed to start an emergency offer.")
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE (craft_name=%s OR craft_name='Foremen')
                      AND coordinator_username=%s
                    """,
                    (craft, broadcast_by),
                )
                if cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins may broadcast only for their assigned crafts."
                    )

            existing_candidates = set()
            cursor.execute(
                """
                SELECT employee_number FROM overtime.coverage_offers
                WHERE slot_id=%s AND status IN ('offered', 'accepted')
                FOR UPDATE
                """,
                (slot_id,),
            )
            existing_candidates.update(row[0] for row in cursor.fetchall())
            description = slot_offer_description(cursor, slot_id)
            created = 0
            for candidate in candidates:
                employee_number = candidate["employee_number"]
                if employee_number in existing_candidates:
                    continue
                cursor.execute(
                    """
                    INSERT INTO overtime.coverage_offers
                        (slot_id, employee_number, offered_by, offer_source,
                         scheduled_hours)
                    VALUES (%s, %s, %s, 'emergency', 8)
                    RETURNING id
                    """,
                    (slot_id, employee_number, broadcast_by),
                )
                cursor.fetchone()
                insert_notification(
                    cursor,
                    candidate["username"],
                    f"Emergency {description}: {work_date:%m-%d-%Y}, "
                    f"{shift}. Respond in Available overtime.",
                )
                created += 1
            if created:
                cursor.execute(
                    """
                    UPDATE overtime.coverage_slots
                    SET status='offered', updated_at=CURRENT_TIMESTAMP
                    WHERE id=%s
                    """,
                    (slot_id,),
                )
            return created


def automatic_fallback_pass(
    database_url: str, *, max_slots: int = 50
) -> int:
    if max_slots <= 0:
        raise ValueError("The maximum slot count must be positive.")
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT s.id
                FROM overtime.coverage_slots AS s
                LEFT JOIN overtime.coverage_absences AS ca ON ca.id=s.absence_id
                CROSS JOIN overtime.coverage_config AS config
                WHERE s.status='blanked'
                  AND (ca.status='active' OR s.extra_request_id IS NOT NULL)
                  AND config.config_id=1
                  AND config.automatic_fallback_enabled
                  AND config.admin_timeout_minutes IS NOT NULL
                  AND config.automatic_fallback_enabled_at IS NOT NULL
                  AND (
                      EXISTS (
                          SELECT 1
                          FROM overtime.coverage_offers AS previous_offer
                          WHERE previous_offer.id=(
                              SELECT MAX(latest_offer.id)
                              FROM overtime.coverage_offers AS latest_offer
                              WHERE latest_offer.slot_id=s.id
                          )
                            AND previous_offer.offer_source='automatic'
                            AND previous_offer.status='declined'
                      )
                      OR GREATEST(
                          s.updated_at,
                          config.automatic_fallback_enabled_at
                      ) + (
                          config.admin_timeout_minutes * INTERVAL '1 minute'
                      ) <= CURRENT_TIMESTAMP
                  )
                ORDER BY s.updated_at, s.id
                LIMIT %s
                """,
                (max_slots,),
            )
            slot_ids = [row[0] for row in cursor.fetchall()]

    offers_created = 0
    for slot_id in slot_ids:
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT s.work_date, s.shift, s.craft, s.updated_at
                    FROM overtime.coverage_slots AS s
                    LEFT JOIN overtime.coverage_absences AS ca
                      ON ca.id=s.absence_id
                    WHERE s.id=%s AND s.status='blanked'
                      AND (ca.status='active' OR s.extra_request_id IS NOT NULL)
                    FOR UPDATE OF s
                    """,
                    (slot_id,),
                )
                slot = cursor.fetchone()
                if slot is None:
                    continue
                work_date, shift, craft, slot_updated_at = slot
                cursor.execute(
                    """
                    SELECT automatic_fallback_enabled,
                           admin_timeout_minutes,
                           automatic_fallback_enabled_at,
                           report_timezone,
                           CURRENT_TIMESTAMP,
                           CURRENT_DATE
                    FROM overtime.coverage_config
                    WHERE config_id=1
                    FOR SHARE
                    """
                )
                config = cursor.fetchone()
                if (
                    config is None
                    or not config[0]
                    or config[1] is None
                    or config[2] is None
                ):
                    continue
                enabled, timeout_minutes, enabled_at, report_timezone, now, today = config
                due_at = max(slot_updated_at, enabled_at) + timedelta(
                    minutes=timeout_minutes
                )
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM overtime.coverage_offers AS previous_offer
                        WHERE previous_offer.id=(
                            SELECT MAX(latest_offer.id)
                            FROM overtime.coverage_offers AS latest_offer
                            WHERE latest_offer.slot_id=%s
                        )
                          AND previous_offer.offer_source='automatic'
                          AND previous_offer.status='declined'
                    )
                    """,
                    (slot_id,),
                )
                immediately_continue = cursor.fetchone()[0]
                if now < due_at and not immediately_continue:
                    continue
                if report_timezone:
                    try:
                        local_now = now.astimezone(
                            ZoneInfo(report_timezone)
                        ).replace(tzinfo=None)
                    except ZoneInfoNotFoundError as error:
                        raise ValueError(
                            f"Unknown report time zone: {report_timezone}"
                        ) from error
                    if shift_interval(work_date, shift)[1] <= local_now:
                        continue
                elif work_date <= today:
                    continue

                candidate = next(
                    (
                        person
                        for person in eligible_candidates(database_url, slot_id)
                        if person["gf_approval_state"] != "approval_required"
                    ),
                    None,
                )
                if candidate is None:
                    continue
                cursor.execute(
                    """
                    INSERT INTO overtime.coverage_offers
                        (slot_id, employee_number, offered_by, offer_source,
                         scheduled_hours)
                    VALUES (%s, %s, NULL, 'automatic', 8)
                    RETURNING id
                    """,
                    (slot_id, candidate["employee_number"]),
                )
                cursor.fetchone()
                description = slot_offer_description(cursor, slot_id)
                cursor.execute(
                    """
                    UPDATE overtime.coverage_slots
                    SET status='offered', updated_at=CURRENT_TIMESTAMP
                    WHERE id=%s
                    """,
                    (slot_id,),
                )
                insert_notification(
                    cursor,
                    candidate["username"],
                    f"Automatic {description}: {work_date:%m-%d-%Y}, "
                    f"{shift}. Respond in Available overtime.",
                )
                notify_craft_admins(
                    cursor,
                    craft,
                    f"Automatic coverage offer sent for {work_date:%m-%d-%Y}, "
                    f"{shift} to {candidate['name']}.",
                )
                offers_created += 1
    return offers_created


def respond_to_offer(
    database_url: str, *, offer_id: int, employee_number: str, accept: bool
) -> None:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.slot_id, o.status, o.scheduled_hours, s.status,
                       s.work_date, s.shift, s.craft, s.employee_number,
                       COALESCE(target.name, 'extra staffing')
                FROM overtime.coverage_offers AS o
                JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
                LEFT JOIN overtime.users AS target
                  ON target.employee_number=s.employee_number
                WHERE o.id=%s AND o.employee_number=%s
                FOR UPDATE OF o, s
                """,
                (offer_id, employee_number),
            )
            row = cursor.fetchone()
            if row is None or row[1] != "offered" or row[3] != "offered":
                raise ValueError("This offer is no longer awaiting your response.")
            (
                slot_id,
                _,
                hours,
                _,
                work_date,
                shift,
                craft,
                target_employee,
                target_name,
            ) = row
            outcome = "accepted" if accept else "declined"
            cursor.execute(
                """
                UPDATE overtime.coverage_offers
                SET status=%s, responded_at=CURRENT_TIMESTAMP
                WHERE id=%s AND status='offered'
                """,
                (outcome, offer_id),
            )
            cursor.execute(
                """
                INSERT INTO overtime.coverage_overtime_ledger
                    (offer_id, employee_number, hours, outcome)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (offer_id) DO NOTHING
                """,
                (offer_id, employee_number, hours, outcome),
            )
            if accept:
                cursor.execute(
                    """
                    UPDATE overtime.coverage_offers
                    SET status='cancelled_before_acceptance',
                        responded_at=CURRENT_TIMESTAMP
                    WHERE slot_id=%s AND id<>%s AND status='offered'
                    RETURNING employee_number
                    """,
                    (slot_id, offer_id),
                )
                replaced_candidates = cursor.fetchall()
                for (replaced_employee,) in replaced_candidates:
                    cursor.execute(
                        """
                        SELECT username FROM overtime.user_accounts
                        WHERE employee_number=%s AND is_active
                        """,
                        (replaced_employee,),
                    )
                    replaced_account = cursor.fetchone()
                    if replaced_account:
                        insert_notification(
                            cursor,
                            replaced_account[0],
                            f"Another candidate accepted coverage for "
                            f"{work_date:%m-%d-%Y}, {shift}. This offer is closed.",
                        )
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM overtime.coverage_offers
                    WHERE slot_id=%s AND status='offered'
                )
                """,
                (slot_id,),
            )
            other_offers_pending = cursor.fetchone()[0]
            cursor.execute(
                """
                UPDATE overtime.coverage_slots
                SET status=%s, assigned_offer_id=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (
                    "covered" if accept else ("offered" if other_offers_pending else "blanked"),
                    offer_id if accept else None,
                    slot_id,
                ),
            )
            candidate_username = cursor.execute(
                """
                SELECT username FROM overtime.user_accounts
                WHERE employee_number=%s
                """,
                (employee_number,),
            ).fetchone()[0]
            if accept:
                insert_notification(
                    cursor,
                    candidate_username,
                    f"You accepted coverage for {work_date:%m-%d-%Y}, {shift}.",
                )
                cursor.execute(
                    """
                    SELECT username FROM overtime.user_accounts
                    WHERE employee_number=%s
                    """,
                    (target_employee,),
                )
                affected_employee = cursor.fetchone()
                if affected_employee:
                    insert_notification(
                        cursor,
                        affected_employee[0],
                        f"Coverage has been assigned for your job on "
                        f"{work_date:%m-%d-%Y}.",
                    )
                notify_craft_admins(
                    cursor,
                    craft,
                    f"Coverage accepted for {target_name} on "
                    f"{work_date:%m-%d-%Y}, {shift}.",
                )
            else:
                insert_notification(
                    cursor,
                    candidate_username,
                    f"You declined coverage for {work_date:%m-%d-%Y}, {shift}. "
                    "The scheduled hours are included in your overtime balance.",
                )
                notify_craft_admins(
                    cursor,
                    craft,
                    f"Coverage declined for {target_name} on "
                    f"{work_date:%m-%d-%Y}, {shift}; the slot is open again.",
                )


def withdraw_accepted_offer(
    database_url: str, *, offer_id: int, employee_number: str
) -> None:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.slot_id, o.status, s.work_date, s.shift, s.craft,
                       s.employee_number, COALESCE(target.name, 'extra staffing'), who.name
                FROM overtime.coverage_offers AS o
                JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
                LEFT JOIN overtime.users AS target
                  ON target.employee_number=s.employee_number
                JOIN overtime.users AS who
                  ON who.employee_number=o.employee_number
                WHERE o.id=%s AND o.employee_number=%s
                FOR UPDATE OF o, s
                """,
                (offer_id, employee_number),
            )
            row = cursor.fetchone()
            if row is None or row[1] != "accepted":
                raise ValueError("Only coverage you accepted can be cancelled.")
            slot_id, _, work_date, shift, craft, absent_employee, target_name, who_name = row
            if work_date < date.today():
                raise ValueError("This coverage date has already passed.")
            cursor.execute(
                """
                UPDATE overtime.coverage_offers
                SET status='cancelled_after_acceptance',
                    responded_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (offer_id,),
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_slots
                SET status='blanked', assigned_offer_id=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (slot_id,),
            )
            cursor.execute(
                "SELECT username FROM overtime.user_accounts WHERE employee_number=%s",
                (absent_employee,),
            )
            affected = cursor.fetchone()
            if affected:
                insert_notification(
                    cursor,
                    affected[0],
                    f"Coverage for your job on {work_date:%m-%d-%Y} changed; "
                    "the slot is open again.",
                )
            notify_craft_admins(
                cursor,
                craft,
                f"{who_name} cancelled coverage for {target_name} on "
                f"{work_date:%m-%d-%Y}, {shift}. It needs coverage again.",
            )


def end_coverage_offer(
    database_url: str,
    *,
    offer_id: int,
    changed_by: str,
    outcome: str,
) -> None:
    if outcome not in ("cancelled_after_acceptance", "no_show"):
        raise ValueError("Unsupported accepted-offer outcome.")
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT o.slot_id, o.employee_number, o.status,
                       s.work_date, s.shift, s.craft, s.employee_number
                FROM overtime.coverage_offers AS o
                JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
                WHERE o.id=%s FOR UPDATE OF o, s
                """,
                (offer_id,),
            )
            row = cursor.fetchone()
            if row is None or row[2] != "accepted":
                raise ValueError("Only accepted coverage can be cancelled or marked no-show.")
            slot_id, assigned_employee, _, work_date, shift, craft, absent_employee = row
            cursor.execute(
                """
                SELECT role FROM overtime.user_accounts
                WHERE username=%s AND is_active FOR UPDATE
                """,
                (changed_by,),
            )
            actor = cursor.fetchone()
            if actor is None or actor[0] not in ("admin", "superuser"):
                raise PermissionError("You are not allowed to change this coverage assignment.")
            if actor[0] == "admin":
                cursor.execute(
                    """
                    SELECT 1 FROM overtime.craft_coordinators
                    WHERE (craft_name=%s OR craft_name='Foremen')
                      AND coordinator_username=%s
                    """,
                    (craft, changed_by),
                )
                if cursor.fetchone() is None:
                    raise PermissionError(
                        "Admins may change coverage only for their assigned crafts."
                    )
            cursor.execute(
                """
                UPDATE overtime.coverage_offers
                SET status=%s, responded_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (outcome, offer_id),
            )
            cursor.execute(
                """
                UPDATE overtime.coverage_slots
                SET status='blanked', assigned_offer_id=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (slot_id,),
            )
            cursor.execute(
                "SELECT username FROM overtime.user_accounts WHERE employee_number=%s",
                (assigned_employee,),
            )
            assigned = cursor.fetchone()
            if assigned:
                insert_notification(
                    cursor,
                    assigned[0],
                    f"Coverage for {work_date:%m-%d-%Y}, {shift} is no longer assigned. "
                    "Accepted hours remain in your overtime balance.",
                )
            cursor.execute(
                "SELECT username FROM overtime.user_accounts WHERE employee_number=%s",
                (absent_employee,),
            )
            affected = cursor.fetchone()
            if affected:
                insert_notification(
                    cursor,
                    affected[0],
                    f"Coverage for your job on {work_date:%m-%d-%Y} changed; "
                    "the slot is open again.",
                )
            notify_craft_admins(
                cursor,
                craft,
                f"Coverage for {work_date:%m-%d-%Y}, {shift} is open again.",
            )
