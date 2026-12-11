import calendar
import contextlib
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import psycopg
import streamlit as st
from foreman_coverage import ensure_foreman_schema
from foreman_portal import render_foreman_portal
from coverage_workflow import (
    approve_over_six_day_exception,
    broadcast_coverage_slot,
    cancel_gf_absence,
    create_gf_absence,
    create_extra_staffing_request,
    notify_craft_admins,
    eligible_candidates,
    end_coverage_offer,
    ensure_coverage_schema,
    review_employee_request,
    review_availability_requests,
    set_availability_auto_review,
    offer_coverage_slot,
    respond_to_offer,
    withdraw_accepted_offer,
)
from rules_reference import (
    build_button_workflows_html,
    build_button_workflows_pdf,
    build_rules_html,
    build_rules_pdf,
    build_user_directions_html,
    build_user_directions_pdf,
)
from off_calendar import (
    WEEKDAYS,
    build_calendar_pdf,
    entries_by_day,
    month_weeks,
    short_name,
)

st.set_page_config(
    page_title="Overtime Portal",
    page_icon="static/favicon-32.png",
    layout="wide",
    initial_sidebar_state="collapsed",
)
st.html(
    """
    <script>
    (() => {
      const links = [
        ["apple-touch-icon", "/app/static/apple-touch-icon.png"],
        ["icon", "/app/static/favicon-32.png"],
        ["manifest", "/app/static/site.webmanifest"]
      ];
      for (const [rel, href] of links) {
        let link = document.head.querySelector(`link[rel="${rel}"]`);
        if (!link) {
          link = document.createElement("link");
          link.rel = rel;
          document.head.appendChild(link);
        }
        link.href = href;
      }
      const metadata = [
        ["apple-mobile-web-app-capable", "yes"],
        ["apple-mobile-web-app-title", "NJT Overtime"],
        ["apple-mobile-web-app-status-bar-style", "default"],
        ["mobile-web-app-capable", "yes"],
        ["theme-color", "#123b5d"]
      ];
      for (const [name, content] of metadata) {
        let meta = document.head.querySelector(`meta[name="${name}"]`);
        if (!meta) {
          meta = document.createElement("meta");
          meta.name = name;
          document.head.appendChild(meta);
        }
        meta.content = content;
      }
    })();
    </script>
    """,
    unsafe_allow_javascript=True,
)
st.html(
    """
    <style>
    .st-key-registration_employee_number label,
    .st-key-registration_employee_number label p,
    .st-key-registration_employee_number [data-testid="stWidgetLabel"],
    .st-key-registration_employee_number [data-testid="stWidgetLabel"] p {
        color: #fafafa !important;
        opacity: 1 !important;
    }
    input:disabled {
        -webkit-text-fill-color: #fafafa !important;
        color: #fafafa !important;
        opacity: 1 !important;
    }
    input::placeholder,
    textarea::placeholder {
        opacity: 0.4 !important;
        font-weight: 300 !important;
    }
    input:not([type="checkbox"]):not([type="radio"]),
    textarea,
    select,
    div[data-baseweb="select"] input {
        font-size: 16px !important;
    }
    img[alt="NJ TRANSIT logo"] {
        height: 2.5rem !important;
        width: auto !important;
        max-width: 100%;
        object-fit: contain;
    }
    @media (max-width: 640px) {
        [data-testid="stAppViewBlockContainer"] {
            padding: 0.75rem 0.75rem 1.5rem;
        }
        h1 {
            font-size: 1.65rem !important;
        }
        h2 {
            font-size: 1.3rem !important;
        }
        h3 {
            font-size: 1.1rem !important;
        }
        .stTabs [data-baseweb="tab-list"] {
            gap: 0.3rem;
            overflow-x: auto;
            flex-wrap: nowrap;
        }
        .stTabs [data-baseweb="tab"] {
            flex: 0 0 auto;
            max-width: none;
            min-width: max-content;
            padding: 0.45rem 0.7rem;
            white-space: nowrap;
        }
        [data-testid="stDataFrame"] {
            max-width: 100%;
            overflow-x: auto;
        }
        [data-testid="stButton"] button,
        [data-testid="stFormSubmitButton"] button {
            min-height: 2.5rem;
        }
        img[alt="NJ TRANSIT logo"] {
            height: 1.65rem !important;
            width: auto !important;
            max-width: 100%;
            object-fit: contain;
        }
    }
    </style>
    """
)

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL must be set to connect to PostgreSQL.")

ROLE_LABELS = {
    "superuser": "Supervisor",
    "gf": "General Foreman",
    "admin": "Admin",
    "user": "User",
}
PROTECTED_SUPERUSER_USERNAME = "510070"
FIXED_CRAFT_PREFIXES = {
    "Foremen": "SMV",
    "Electrician": "GMV",
    "Car Inspector": "QMV",
    "Cam": "WMV",
    "Machinist": "EMV",
    "Laborer": "HMV",
    "Pipefitter": "KMV",
}
PASSWORD_ITERATIONS = 310_000


def _timezone_is_invalid(timezone_name: str) -> bool:
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        return True
    return False


DAY_OFF_OPTIONS = {
    "Saturday/Sunday (SS)": "SS",
    "Sunday/Monday (SM)": "SM",
    "Monday/Tuesday (MT)": "MT",
    "Tuesday/Wednesday (TW)": "TW",
    "Wednesday/Thursday (WT)": "WT",
    "Thursday/Friday (TF)": "TF",
    "Friday/Saturday (FS)": "FS",
}

JOB_SYMBOL_PATTERN = re.compile(r"[A-Z]{3}-\d{2}-(SS|SM|MT|TW|WT|TF|FS)")
JOB_SYMBOL_BASE_PATTERN = re.compile(r"[A-Z]{3}-\d{2}")
DAY_OFF_LABELS = {code: label for label, code in DAY_OFF_OPTIONS.items()}


def normalize_job_symbol(symbol):
    return symbol.strip().upper()


def job_symbol_format_error(symbol):
    entered_symbol = symbol or "(blank)"
    return (
        f"Job Symbol {entered_symbol!r} is invalid. Enter the full symbol in "
        "XXX-00-SS format, for example GMV-06-SM."
    )


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt),
        PASSWORD_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt}${digest}"


def verify_password(password, encoded):
    try:
        algorithm, iterations, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt),
            int(iterations),
        ).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


PASSWORD_MIN_LENGTH = 10
COMMON_PASSWORDS = {
    "password", "password1", "password12", "password123", "passw0rd",
    "qwertyuiop", "qwerty123", "1234567890", "0123456789", "0987654321",
    "123456789", "12345678", "iloveyou1", "welcome123", "letmein123",
    "administrator", "admin12345", "changeme123", "overtime123", "njtransit1",
    "abcdefghij", "abc1234567", "monkey1234", "dragon1234",
}
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_MINUTES = 15


def password_policy_error(password, employee_number=""):
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Passwords must be at least {PASSWORD_MIN_LENGTH} characters."
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or len(set(lowered)) <= 2:
        return "That password is too common or too simple. Choose a different one."
    if employee_number and employee_number.lower() in lowered:
        return "Your password cannot contain your employee number."
    return None


def _login_identifier(employee_number):
    return employee_number.strip().lower()[:64]


def login_lock_minutes_remaining(employee_number):
    locked = db_query(
        """
        SELECT CEIL(EXTRACT(EPOCH FROM (locked_until - CURRENT_TIMESTAMP)) / 60)
               AS minutes
        FROM overtime.login_attempts
        WHERE identifier=%s AND locked_until > CURRENT_TIMESTAMP
        """,
        (_login_identifier(employee_number),),
    )
    return int(locked.iloc[0]["minutes"]) if not locked.empty else 0


def record_failed_login(employee_number, max_failures=None):
    identifier = _login_identifier(employee_number)
    max_failures = max_failures or LOGIN_MAX_FAILURES
    db_execute(
        """
        INSERT INTO overtime.login_attempts (identifier, failed_count, last_failed_at)
        VALUES (%s, 1, CURRENT_TIMESTAMP)
        ON CONFLICT (identifier) DO UPDATE
        SET failed_count = CASE
                WHEN overtime.login_attempts.last_failed_at
                     < CURRENT_TIMESTAMP - make_interval(mins => %s)
                    THEN 1
                ELSE overtime.login_attempts.failed_count + 1
            END,
            last_failed_at = CURRENT_TIMESTAMP
        """,
        (identifier, LOGIN_LOCK_MINUTES),
    )
    db_execute(
        """
        UPDATE overtime.login_attempts
        SET locked_until = CURRENT_TIMESTAMP + make_interval(mins => %s)
        WHERE identifier=%s AND failed_count >= %s
        """,
        (LOGIN_LOCK_MINUTES, identifier, max_failures),
    )


def audit_log(event, detail="", actor=None):
    # Auditing must never break the action being audited.
    try:
        db_execute(
            "INSERT INTO overtime.audit_log (actor, event, detail) VALUES (%s, %s, %s)",
            (
                actor if actor is not None else st.session_state.get("auth_username"),
                event,
                str(detail)[:500],
            ),
        )
    except Exception:
        pass


def clear_failed_logins(employee_number):
    db_execute(
        "DELETE FROM overtime.login_attempts WHERE identifier=%s",
        (_login_identifier(employee_number),),
    )


def db_query(query, params=()):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
            return pd.DataFrame(rows, columns=[column.name for column in cursor.description])


def db_execute(query, params=()):
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(query, params)


db_execute("CREATE SCHEMA IF NOT EXISTS overtime")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.users (
    employee_number TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT,
    email TEXT,
    registration_role TEXT NOT NULL DEFAULT 'user'
        CHECK (registration_role IN ('superuser', 'admin', 'user')),
    craft TEXT NOT NULL,
    shift TEXT NOT NULL,
    job_symbol TEXT NOT NULL,
    notes TEXT
)
""")
db_execute("ALTER TABLE overtime.users ADD COLUMN IF NOT EXISTS phone TEXT")
db_execute("ALTER TABLE overtime.users ADD COLUMN IF NOT EXISTS email TEXT")
db_execute("""
ALTER TABLE overtime.users
ADD COLUMN IF NOT EXISTS registration_role TEXT NOT NULL DEFAULT 'user'
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.employee_shift_overrides (
    employee_number TEXT NOT NULL
        REFERENCES overtime.users(employee_number)
        ON UPDATE CASCADE ON DELETE CASCADE,
    weekday TEXT NOT NULL CHECK (
        weekday IN (
            'Sunday', 'Monday', 'Tuesday', 'Wednesday',
            'Thursday', 'Friday', 'Saturday'
        )
    ),
    shift TEXT NOT NULL CHECK (shift IN ('2-10PM', '10-6AM', '6-2PM')),
    PRIMARY KEY (employee_number, weekday)
)
""")
db_execute("""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'users_registration_role_check'
          AND conrelid = 'overtime.users'::regclass
    ) THEN
        ALTER TABLE overtime.users
        ADD CONSTRAINT users_registration_role_check
        CHECK (registration_role IN ('superuser', 'admin', 'user'));
    END IF;
END
$$
""")

db_execute("""
CREATE TABLE IF NOT EXISTS overtime.job_symbols (
    symbol_code TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    associated_craft TEXT NOT NULL,
    default_shift TEXT NOT NULL
)
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.crafts (
    craft_name TEXT PRIMARY KEY,
    prefix TEXT NOT NULL UNIQUE CHECK (prefix ~ '^[A-Z]{3}$')
)
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.app_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL
)
""")
db_execute("UPDATE overtime.users SET craft='Foremen' WHERE craft='Foreman'")
db_execute(
    "UPDATE overtime.job_symbols SET associated_craft='Foremen' WHERE associated_craft='Foreman'"
)
for craft_name, prefix in (
    ("Foremen", "FOR"),
    ("Electrician", "ELE"),
    ("Car Inspector", "CAR"),
    ("Cam", "CAM"),
    ("Machinist", "MAC"),
    ("Laborer", "LAB"),
    ("Other", "OTH"),
    ("Pipefitter", "KMV"),
):
    db_execute(
        """
        INSERT INTO overtime.crafts (craft_name, prefix)
        VALUES (%s, %s)
        ON CONFLICT (craft_name) DO NOTHING
        """,
        (craft_name, prefix),
    )
if db_query(
    "SELECT 1 FROM overtime.app_settings WHERE setting_key='gmv_electrician_prefix_migrated'"
).empty:
    db_execute(
        "UPDATE overtime.crafts SET prefix='GMV' WHERE craft_name='Electrician'"
    )
    db_execute(
        "UPDATE overtime.users SET craft='Electrician' WHERE job_symbol LIKE %s",
        ("GMV-%",),
    )
    db_execute(
        """
        UPDATE overtime.job_symbols
        SET associated_craft='Electrician'
        WHERE symbol_code LIKE %s
        """,
        ("GMV-%",),
    )
    db_execute(
        """
        INSERT INTO overtime.app_settings (setting_key, setting_value)
        VALUES ('gmv_electrician_prefix_migrated', 'true')
        """
    )

if db_query(
    "SELECT 1 FROM overtime.app_settings WHERE setting_key='standard_craft_prefixes_migrated'"
).empty:
    standard_migration = [
        ("FOR", "SMV", "Foremen"),
        ("SMV", "SMV", "Foremen"),
        ("ELE", "GMV", "Electrician"),
        ("GMV", "GMV", "Electrician"),
        ("CAR", "QMV", "Car Inspector"),
        ("QMV", "QMV", "Car Inspector"),
        ("CAM", "WMV", "Cam"),
        ("WMV", "WMV", "Cam"),
        ("MAC", "EMV", "Machinist"),
        ("EMV", "EMV", "Machinist"),
        ("LAB", "HMV", "Laborer"),
        ("HMV", "HMV", "Laborer"),
        ("KMV", "KMV", "Pipefitter"),
    ]
    migration_values = ", ".join(["(%s, %s, %s)"] * len(standard_migration))
    migration_params = tuple(value for mapping in standard_migration for value in mapping)
    target_prefixes = list(FIXED_CRAFT_PREFIXES.values())
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT prefix, craft_name
                FROM overtime.crafts
                WHERE prefix = ANY(%s)
                """,
                (target_prefixes,),
            )
            for existing_prefix, existing_craft in cursor.fetchall():
                if FIXED_CRAFT_PREFIXES.get(existing_craft) != existing_prefix:
                    raise RuntimeError(
                        f"Cannot reserve standard craft prefix {existing_prefix}: "
                        f"it is currently assigned to {existing_craft}."
                    )

            prefix_map = f"""
                (VALUES {migration_values}) AS prefix_map(old_prefix, new_prefix, craft_name)
            """
            for table, symbol_column, craft_column in (
                ("overtime.users", "job_symbol", "craft"),
                ("overtime.job_symbols", "symbol_code", "associated_craft"),
                ("overtime.requests", "job_symbol", None),
            ):
                set_clause = (
                    f"{symbol_column} = prefix_map.new_prefix || "
                    f"substring(target.{symbol_column} from 4)"
                )
                if craft_column:
                    set_clause += f", {craft_column} = prefix_map.craft_name"
                cursor.execute(
                    f"""
                    UPDATE {table} AS target
                    SET {set_clause}
                    FROM {prefix_map}
                    WHERE target.{symbol_column} LIKE
                        concat(prefix_map.old_prefix, '-', chr(37))
                    """,
                    migration_params,
                )

            for craft_name, prefix in FIXED_CRAFT_PREFIXES.items():
                cursor.execute(
                    "UPDATE overtime.crafts SET prefix=%s WHERE craft_name=%s",
                    (prefix, craft_name),
                )
            cursor.execute(
                """
                INSERT INTO overtime.app_settings (setting_key, setting_value)
                VALUES ('standard_craft_prefixes_migrated', 'true')
                """
            )

CRAFT_PREFIXES = dict(
    db_query("SELECT craft_name, prefix FROM overtime.crafts ORDER BY craft_name").itertuples(
        index=False, name=None
    )
)
CRAFT_BY_PREFIX = {prefix: craft for craft, prefix in CRAFT_PREFIXES.items()}
REGISTRATION_CRAFT_LABELS = {
    "Foremen": "Foreman",
    "Car Inspector": "Car Inspector",
    "Electrician": "Electrician",
    "Machinist": "Machinist",
    "Pipefitter": "Pipefitter",
    "Laborer": "Laborer",
    "Cam": "CAM",
}
REGISTRATION_CRAFTS = tuple(
    craft
    for craft in REGISTRATION_CRAFT_LABELS
    if craft in CRAFT_PREFIXES
)
SHIFT_OPTIONS = ["2-10PM", "10-6AM", "6-2PM"]
AVAILABILITY_DAYS = [
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
]
WEEKDAY_OPTIONS = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
REPORT_OFF_REASON_ABBREVIATIONS = {
    "Vacation Week": "VW",
    "Vacation Day": "VD",
    "Personal Day": "PD",
    "No Pay": "NP",
    "FMLA": "FMLA",
    "Training at another site": "Training at another site",
}
CRAFT_ABBREVIATIONS = {
    "Electrician": "ELECT",
    "Car Inspector": "CI",
    "Cam": "CAM",
    "CAM": "CAM",
    "Machinist": "MACH",
    "Laborer": "LAB",
}


def display_request_type(request_type, reason):
    if request_type == "report_off" and not pd.isna(reason):
        return REPORT_OFF_REASON_ABBREVIATIONS.get(
            str(reason), request_type.replace("_", " ").title()
        )
    return request_type.replace("_", " ").title()


def display_craft(craft):
    if pd.isna(craft):
        return craft
    return CRAFT_ABBREVIATIONS.get(str(craft), craft)


def get_availability_date(weekday, repeat_weekly, reference_date=None):
    reference_date = reference_date or date.today()
    weekday_index = WEEKDAY_OPTIONS.index(weekday)
    week_start = reference_date - timedelta(days=reference_date.weekday())
    target_date = week_start + timedelta(days=weekday_index)
    if repeat_weekly and target_date < reference_date:
        target_date += timedelta(days=7)
    return target_date


def display_availability(weekday, repeat_weekly, request_date=None):
    if pd.isna(weekday) or not weekday:
        return (
            request_date.strftime("%A, %m-%d-%Y")
            if request_date is not None
            else "—"
        )
    recurrence = "Every week" if repeat_weekly else "Just this week"
    return f"{weekday} ({recurrence})"


db_execute("ALTER TABLE overtime.users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.user_accounts (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('superuser', 'admin', 'user')),
    employee_number TEXT REFERENCES overtime.users(employee_number)
        ON UPDATE CASCADE ON DELETE CASCADE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
)
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.login_attempts (
    identifier TEXT PRIMARY KEY,
    failed_count INTEGER NOT NULL DEFAULT 0,
    last_failed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    locked_until TIMESTAMPTZ
)
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.audit_log (
    id BIGSERIAL PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor TEXT,
    event TEXT NOT NULL,
    detail TEXT
)
""")
db_execute(f"""
CREATE OR REPLACE FUNCTION overtime.protect_master_superuser()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_TABLE_NAME = 'user_accounts' THEN
        IF OLD.username = '{PROTECTED_SUPERUSER_USERNAME}'
           OR OLD.employee_number = '{PROTECTED_SUPERUSER_USERNAME}' THEN
            RAISE EXCEPTION 'Master Supervisor account cannot be deleted';
        END IF;
    ELSIF TG_TABLE_NAME = 'users' THEN
        IF OLD.employee_number = '{PROTECTED_SUPERUSER_USERNAME}'
           OR EXISTS (
               SELECT 1
               FROM overtime.user_accounts
               WHERE username = '{PROTECTED_SUPERUSER_USERNAME}'
                 AND employee_number = OLD.employee_number
           ) THEN
            RAISE EXCEPTION 'Master Supervisor employee cannot be deleted';
        END IF;
    END IF;
    RETURN OLD;
END;
$$
""")
for trigger_name, table_name in (
    ("protect_master_superuser_account_delete", "user_accounts"),
    ("protect_master_superuser_employee_delete", "users"),
):
    trigger_exists = db_query(
        """
        SELECT 1
        FROM pg_trigger
        WHERE tgname=%s
          AND tgrelid=%s::regclass
          AND NOT tgisinternal
        """,
        (trigger_name, f"overtime.{table_name}"),
    )
    if trigger_exists.empty:
        db_execute(f"""
        CREATE TRIGGER {trigger_name}
        BEFORE DELETE ON overtime.{table_name}
        FOR EACH ROW EXECUTE FUNCTION overtime.protect_master_superuser()
        """)
db_execute("""
CREATE UNIQUE INDEX IF NOT EXISTS user_accounts_employee_number_unique
ON overtime.user_accounts (employee_number)
WHERE employee_number IS NOT NULL
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.craft_coordinators (
    craft_name TEXT NOT NULL
        REFERENCES overtime.crafts(craft_name) ON UPDATE CASCADE ON DELETE CASCADE,
    coordinator_username TEXT NOT NULL
        REFERENCES overtime.user_accounts(username) ON DELETE CASCADE,
    PRIMARY KEY (craft_name, coordinator_username)
)
""")
db_execute("""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname='craft_coordinators_pkey'
          AND conrelid='overtime.craft_coordinators'::regclass
          AND array_length(conkey, 1)=1
    ) THEN
        ALTER TABLE overtime.craft_coordinators DROP CONSTRAINT craft_coordinators_pkey;
        ALTER TABLE overtime.craft_coordinators
            ADD PRIMARY KEY (craft_name, coordinator_username);
    END IF;
END $$
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.password_reset_tokens (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    username TEXT NOT NULL REFERENCES overtime.user_accounts(username) ON DELETE CASCADE,
    token_hash TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    used_at TIMESTAMPTZ
)
""")
db_execute("""
CREATE TABLE IF NOT EXISTS overtime.requests (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    employee_number TEXT NOT NULL REFERENCES overtime.users(employee_number)
        ON UPDATE CASCADE ON DELETE CASCADE,
    request_type TEXT NOT NULL CHECK (request_type IN ('report_off', 'overtime')),
    request_date DATE NOT NULL,
    reason TEXT,
    shift TEXT,
    job_symbol TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewed_by TEXT,
    reviewed_at TIMESTAMPTZ
)
""")
db_execute("ALTER TABLE overtime.requests ADD COLUMN IF NOT EXISTS craft TEXT")
db_execute("ALTER TABLE overtime.requests ADD COLUMN IF NOT EXISTS request_group_id TEXT")
db_execute("ALTER TABLE overtime.requests ADD COLUMN IF NOT EXISTS availability_day TEXT")
db_execute("ALTER TABLE overtime.requests ADD COLUMN IF NOT EXISTS repeats_weekly BOOLEAN")
db_execute("ALTER TABLE overtime.requests ADD COLUMN IF NOT EXISTS notification_method TEXT")
ensure_coverage_schema(DATABASE_URL)
ensure_foreman_schema(DATABASE_URL)
db_execute("""
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'overtime.user_accounts'::regclass
          AND conname = 'user_accounts_employee_number_fkey'
          AND confupdtype <> 'c'
    ) THEN
        ALTER TABLE overtime.user_accounts
        DROP CONSTRAINT user_accounts_employee_number_fkey;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'overtime.user_accounts'::regclass
          AND conname = 'user_accounts_employee_number_fkey'
    ) THEN
        ALTER TABLE overtime.user_accounts
        ADD CONSTRAINT user_accounts_employee_number_fkey
        FOREIGN KEY (employee_number)
        REFERENCES overtime.users(employee_number)
        ON UPDATE CASCADE ON DELETE CASCADE;
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'overtime.requests'::regclass
          AND conname = 'requests_employee_number_fkey'
          AND confupdtype <> 'c'
    ) THEN
        ALTER TABLE overtime.requests
        DROP CONSTRAINT requests_employee_number_fkey;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'overtime.requests'::regclass
          AND conname = 'requests_employee_number_fkey'
    ) THEN
        ALTER TABLE overtime.requests
        ADD CONSTRAINT requests_employee_number_fkey
        FOREIGN KEY (employee_number)
        REFERENCES overtime.users(employee_number)
        ON UPDATE CASCADE ON DELETE CASCADE;
    END IF;
END
$$
""")

if "auth_username" in st.session_state:
    current_account = db_query(
        """
        SELECT a.username, a.role, a.employee_number,
               (a.is_active AND COALESCE(u.is_active, FALSE)
                AND COALESCE(u.craft='Foremen', FALSE)) AS can_login
        FROM overtime.user_accounts AS a
        LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
        WHERE a.username = %s
        """,
        (st.session_state["auth_username"],),
    )
    if current_account.empty or not current_account.iloc[0]["can_login"]:
        st.session_state.pop("auth_username", None)
        st.session_state.pop("auth_role", None)
        st.session_state.pop("employee_number", None)
        st.warning("This account is unavailable. Sign in with an active account.")
        st.rerun()
    st.session_state["auth_role"] = current_account.iloc[0]["role"]
    st.session_state["employee_number"] = current_account.iloc[0]["employee_number"]

def open_account_flow(mode):
    st.session_state["account_flow_mode"] = mode
    st.session_state.pop("account_number_checked", None)
    st.session_state.pop("registration_state", None)
    st.session_state["login_employee_number"] = ""
    st.session_state["login_password"] = ""
    st.session_state["account_employee_number"] = ""
    st.session_state["registration_first_name"] = ""
    st.session_state["registration_last_name"] = ""
    st.session_state["registration_craft"] = None
    st.session_state["registration_symbol_choice"] = None
    st.session_state["registration_full_symbol"] = ""
    st.session_state["registration_email"] = ""
    st.session_state["registration_phone"] = ""
    st.session_state["registration_password"] = ""
    st.session_state["registration_password_confirm"] = ""


def format_symbol_input():
    raw = re.sub(r"[^A-Za-z0-9]", "", st.session_state.get("registration_full_symbol", ""))
    raw = raw.upper()
    parts = [raw[:3], raw[3:5], raw[5:7]]
    st.session_state["registration_full_symbol"] = "-".join(p for p in parts if p)


ALLOWED_COUNTRIES = {"US"}


def request_country_blocked():
    # Cloudflare sets CF-IPCountry on every tunneled request. A request with no
    # Cloudflare headers at all came directly from this PC (port 8501 is bound
    # to localhost only). A tunneled request with no country is blocked.
    try:
        headers = st.context.headers
        country = headers.get("CF-IPCountry")
        tunneled = any(headers.get(h) for h in ("CF-Ray", "CF-Connecting-IP"))
    except Exception:
        return False
    if country is None:
        return tunneled
    return country.strip().upper() not in ALLOWED_COUNTRIES


BOT_USER_AGENT_MARKERS = (
    "curl", "wget", "python", "httpx", "aiohttp", "requests", "scrapy",
    "go-http-client", "java/", "okhttp", "libwww", "httpclient", "node-fetch",
    "axios", "postman", "headless", "phantomjs", "selenium", "puppeteer",
    "playwright", "bot", "spider", "crawl", "scan", "masscan", "nmap", "zgrab",
)
IP_MAX_FAILURES = 15


def client_ip():
    try:
        return (st.context.headers.get("CF-Connecting-IP") or "").strip()[:64]
    except Exception:
        return ""


def request_is_automated_client():
    # Real browsers always send a normal User-Agent. Only tunneled (public)
    # requests are checked; direct requests from this PC are not.
    try:
        headers = st.context.headers
        if not any(headers.get(h) for h in ("CF-Ray", "CF-Connecting-IP")):
            return False
        agent = (headers.get("User-Agent") or "").strip().lower()
    except Exception:
        return False
    return len(agent) < 15 or any(marker in agent for marker in BOT_USER_AGENT_MARKERS)


if request_country_blocked():
    st.error("Access to this site is not available from your location.")
    st.stop()

if request_is_automated_client():
    st.error("Automated access to this site is not allowed.")
    st.stop()

ADMIN_CONTACT_EMAIL = "admin@jgivtek.com"


def render_site_notice():
    st.divider()
    st.caption(
        "Having issues with the site? Take a screenshot and email it to the Admin "
        f"[here](mailto:{ADMIN_CONTACT_EMAIL}?subject=NJT%20Morrisville%20Yard%20portal%20issue)."
    )


if "auth_username" not in st.session_state:
    account_flow_mode = st.session_state.get("account_flow_mode")
    if account_flow_mode and st.button("Back to sign in", key="close_account_flow"):
        st.session_state.pop("account_flow_mode", None)
        st.session_state.pop("account_number_checked", None)
        st.session_state.pop("registration_state", None)
        st.rerun()

    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.image("assets/nj-transit-logo.png", width=40, alt="NJ TRANSIT logo")
        st.title("Welcome to NJT Morrisville Yard")
    st.write("Foremen: report time off and see shared job coverage.")
    st.caption(
        "Phone shortcut: iPhone—Share → Add to Home Screen; "
        "Android—browser menu → Add to Home screen or Install app."
    )
    if not account_flow_mode:
        with st.form("login_form"):
            employee_number = st.text_input(
                "Employee Number",
                key="login_employee_number",
            ).strip()
            password = st.text_input("Password", type="password", key="login_password")
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                sign_in_submitted = st.form_submit_button("Sign in", type="primary")
                st.form_submit_button(
                    "Forgot password?",
                    type="secondary",
                    on_click=open_account_flow,
                    args=("forgot_password",),
                )
                st.form_submit_button(
                    "Create Account",
                    type="secondary",
                    on_click=open_account_flow,
                    args=("create_account",),
                )
        if sign_in_submitted:
            visitor_ip = client_ip()
            ip_key = f"ip:{visitor_ip}" if visitor_ip else None
            lock_minutes = max(
                login_lock_minutes_remaining(employee_number),
                login_lock_minutes_remaining(ip_key) if ip_key else 0,
            )
            if lock_minutes:
                st.error(
                    "Too many failed sign-in attempts. Try again in "
                    f"{lock_minutes} minute(s)."
                )
                audit_log("login_blocked_locked", employee_number[:64], actor=employee_number[:64])
                st.stop()
            account = db_query(
                """
                SELECT a.username, a.password_hash, a.role, a.employee_number,
                       (a.is_active AND COALESCE(u.is_active, FALSE)
                        AND COALESCE(u.craft='Foremen', FALSE)) AS can_login
                FROM overtime.user_accounts AS a
                LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
                WHERE a.employee_number = %s
                   OR (a.employee_number IS NULL AND a.username = %s)
                ORDER BY (a.employee_number = %s) DESC NULLS LAST
                LIMIT 1
                """,
                (employee_number, employee_number, employee_number),
            )
            if (
                not account.empty
                and account.iloc[0]["can_login"]
                and verify_password(password, account.iloc[0]["password_hash"])
            ):
                clear_failed_logins(employee_number)
                audit_log("login_success", actor=account.iloc[0]["username"])
                st.session_state.pop("account_flow_mode", None)
                st.session_state.pop("account_number_checked", None)
                st.session_state.pop("registration_state", None)
                st.session_state["auth_username"] = account.iloc[0]["username"]
                st.session_state["auth_role"] = account.iloc[0]["role"]
                st.session_state["employee_number"] = account.iloc[0]["employee_number"]
                st.rerun()
            record_failed_login(employee_number)
            if ip_key:
                record_failed_login(ip_key, max_failures=IP_MAX_FAILURES)
            audit_log("login_failed", employee_number[:64], actor=employee_number[:64])
            time.sleep(1)
            st.error("Invalid employee number or password, or this is not an active Foremen account.")

    if account_flow_mode:
        registration_active = bool(
            account_flow_mode == "create_account"
            and st.session_state.get("registration_state")
            and st.session_state.get("account_number_checked") == "available"
        )
        account_flow_box = st.container(border=True)
        if not registration_active:
            if account_flow_mode == "forgot_password":
                account_flow_box.subheader("Forgot password?")
                account_flow_box.caption("Enter your employee number to check your account.")
            else:
                account_flow_box.subheader("Create an account")
                account_flow_box.caption("Start by entering your employee number.")

            with account_flow_box.form("account_employee_number_form"):
                entered_employee_number = st.text_input(
                    "Employee Number",
                    key="account_employee_number",
                ).strip()
                check_employee_number = st.form_submit_button("Continue")

            if check_employee_number:
                st.session_state.pop("account_number_checked", None)
                st.session_state.pop("registration_state", None)
                if not entered_employee_number:
                    st.session_state["account_number_checked"] = "empty"
                elif not re.fullmatch(r"\d{6}", entered_employee_number):
                    st.session_state["account_number_checked"] = "invalid_number"
                else:
                    existing_account = db_query(
                        """
                        SELECT username
                        FROM overtime.user_accounts
                        WHERE employee_number = %s
                           OR (employee_number IS NULL AND username = %s)
                        LIMIT 1
                        """,
                        (entered_employee_number, entered_employee_number),
                    )
                    if not existing_account.empty:
                        st.session_state["account_number_checked"] = "exists"
                    elif (
                        account_flow_mode == "create_account"
                        and 999100 <= int(entered_employee_number) <= 999999
                    ):
                        st.session_state["account_number_checked"] = "reserved_number"
                    elif account_flow_mode == "forgot_password":
                        st.session_state["account_number_checked"] = "missing"
                    else:
                        employee_record = db_query(
                            """
                            SELECT employee_number, (is_active AND craft='Foremen') AS is_active
                            FROM overtime.users
                            WHERE employee_number = %s
                            """,
                            (entered_employee_number,),
                        )
                        if not employee_record.empty and not employee_record.iloc[0]["is_active"]:
                            st.session_state["account_number_checked"] = "inactive_roster"
                        else:
                            st.session_state["registration_employee_number"] = entered_employee_number
                            st.session_state["registration_first_name"] = ""
                            st.session_state["registration_last_name"] = ""
                            st.session_state["registration_craft"] = None
                            st.session_state["registration_symbol_choice"] = None
                            st.session_state["registration_full_symbol"] = ""
                            st.session_state["registration_email"] = ""
                            st.session_state["registration_phone"] = ""
                            st.session_state["registration_password"] = ""
                            st.session_state["registration_password_confirm"] = ""
                            st.session_state["account_number_checked"] = "available"
                            st.session_state["registration_state"] = {
                                "employee_number": entered_employee_number,
                                "employee_exists": not employee_record.empty,
                            }
                            st.rerun()

            account_number_checked = st.session_state.get("account_number_checked")
            if account_number_checked == "empty":
                account_flow_box.error("Enter your employee number.")
            elif account_number_checked == "invalid_number":
                account_flow_box.error("Employee Number must contain exactly six digits.")
            elif account_number_checked == "exists":
                account_flow_box.error("Contact an admin; this account already exists.")
            elif account_number_checked == "reserved_number":
                account_flow_box.error(
                    "Employee numbers 999100–999999 are reserved for administrator-created accounts."
                )
            elif account_number_checked == "missing":
                account_flow_box.info(
                    "No account exists for this employee number. If you are an active "
                    "employee, use Create Account."
                )
            elif account_number_checked == "inactive_roster":
                account_flow_box.error(
                    "This employee record is inactive. Contact an administrator."
                )

        with account_flow_box:
            registration_state = st.session_state.get("registration_state")
            if (
                account_flow_mode == "create_account"
                and registration_state
                and st.session_state.get("account_number_checked") == "available"
            ):
                st.text_input(
                    "Employee Number",
                    key="registration_employee_number",
                    disabled=True,
                )
                registration_first = st.text_input(
                    "First Name",
                    placeholder="First name",
                    key="registration_first_name",
                ).strip()
                registration_last = st.text_input(
                    "Last Name",
                    placeholder="Last name",
                    key="registration_last_name",
                ).strip()
                if registration_state["employee_exists"]:
                    registration_job_symbol = None
                    registration_craft = None
                    registration_shift = None
                    registration_email = None
                    registration_phone = None
                else:
                    registration_full_symbol = normalize_job_symbol(
                        st.text_input(
                            "Job Symbol",
                            placeholder="GMV-04-SS",
                            max_chars=9,
                            key="registration_full_symbol",
                            on_change=format_symbol_input,
                            help="Letters and numbers only; dashes are added for you.",
                        )
                    )
                    registration_job_symbol = registration_full_symbol
                    registration_craft = CRAFT_BY_PREFIX.get(registration_job_symbol[:3])
                    registration_shift = st.selectbox(
                        "Shift",
                        SHIFT_OPTIONS,
                        key="registration_shift",
                    )
                    registration_email = st.text_input(
                        "Email Address",
                        placeholder="name@example.com",
                        key="registration_email",
                    ).strip()
                    registration_phone = st.text_input(
                        "Phone Number (optional)",
                        placeholder="555-555-5555",
                        key="registration_phone",
                    ).strip()
                new_account_password = st.text_input(
                    "Choose a password",
                    type="password",
                    key="registration_password",
                )
                new_account_confirm = st.text_input(
                    "Confirm password",
                    type="password",
                    key="registration_password_confirm",
                )
                register_submitted = st.button(
                    "Create Account",
                    key="submit_employee_registration",
                    type="primary",
                )
                if register_submitted:
                    if not registration_first or not registration_last:
                        account_flow_box.error(
                            "Enter your first and last name."
                        )
                    elif password_policy_error(
                        new_account_password, registration_state["employee_number"]
                    ):
                        account_flow_box.error(
                            password_policy_error(
                                new_account_password, registration_state["employee_number"]
                            )
                        )
                    elif new_account_password != new_account_confirm:
                        account_flow_box.error("The passwords do not match.")
                    elif not registration_state["employee_exists"] and not re.fullmatch(
                        r"\d{6}", registration_state["employee_number"]
                    ):
                        account_flow_box.error("Employee Number must contain exactly six digits.")
                    elif not registration_state["employee_exists"] and (
                        999100 <= int(registration_state["employee_number"]) <= 999999
                    ):
                        account_flow_box.error(
                            "Employee numbers 999100–999999 are reserved for administrator-created accounts."
                        )
                    elif (
                        not registration_state["employee_exists"]
                        and not JOB_SYMBOL_PATTERN.fullmatch(registration_job_symbol)
                    ):
                        account_flow_box.error(job_symbol_format_error(registration_job_symbol))
                    elif (
                        not registration_state["employee_exists"]
                        and registration_craft != "Foremen"
                    ):
                        account_flow_box.error(
                            "This portal is for Foremen only. Use your SMV job symbol."
                        )
                    elif (
                        not registration_state["employee_exists"]
                        and registration_shift not in SHIFT_OPTIONS
                    ):
                        account_flow_box.error("Select a valid shift.")
                    elif (
                        not registration_state["employee_exists"]
                        and not re.fullmatch(
                            r"[^@\s]+@[^@\s]+\.[^@\s]+",
                            registration_email or "",
                        )
                    ):
                        account_flow_box.error("Enter a valid Email Address.")
                    else:
                        employee_name = f"{registration_first} {registration_last}".strip()
                        try:
                            with psycopg.connect(DATABASE_URL) as conn:
                                with conn.cursor() as cursor:
                                    if registration_state["employee_exists"]:
                                        cursor.execute(
                                            """
                                            SELECT name, (is_active AND craft='Foremen') AS is_active
                                            FROM overtime.users
                                            WHERE employee_number = %s
                                            FOR UPDATE
                                            """,
                                            (registration_state["employee_number"],),
                                        )
                                        employee = cursor.fetchone()
                                        if (
                                            employee is None
                                            or not employee[1]
                                            or " ".join(str(employee[0]).split()).casefold()
                                            != employee_name.casefold()
                                        ):
                                            raise RuntimeError(
                                                "We could not verify those details against an active "
                                                "employee record."
                                            )
                                    else:
                                        cursor.execute(
                                            """
                                            INSERT INTO overtime.users
                                                (employee_number, name, phone, email,
                                                 registration_role, craft, shift, job_symbol)
                                            VALUES (%s, %s, %s, %s, 'user', %s, %s, %s)
                                            ON CONFLICT (employee_number) DO NOTHING
                                            RETURNING employee_number
                                            """,
                                            (
                                                registration_state["employee_number"],
                                                employee_name,
                                                registration_phone or None,
                                                registration_email,
                                                CRAFT_BY_PREFIX[registration_job_symbol[:3]],
                                                registration_shift,
                                                registration_job_symbol,
                                            ),
                                        )
                                        if cursor.fetchone() is None:
                                            raise RuntimeError(
                                                "That employee number was just added. Check for an "
                                                "existing account or contact an administrator."
                                            )
                                        cursor.execute(
                                            """
                                            INSERT INTO overtime.job_symbols
                                                (symbol_code, description,
                                                 associated_craft, default_shift)
                                            VALUES (%s, 'Added by employee at registration', %s, %s)
                                            ON CONFLICT (symbol_code) DO NOTHING
                                            """,
                                            (
                                                registration_job_symbol,
                                                registration_craft,
                                                registration_shift,
                                            ),
                                        )
                                    cursor.execute(
                                        """
                                        INSERT INTO overtime.user_accounts
                                            (username, password_hash, role, employee_number)
                                        SELECT u.employee_number, %s,
                                               u.registration_role, u.employee_number
                                        FROM overtime.users AS u
                                        WHERE u.employee_number = %s AND u.is_active AND u.craft='Foremen'
                                          AND NOT EXISTS (
                                              SELECT 1 FROM overtime.user_accounts AS a
                                              WHERE a.employee_number = u.employee_number
                                          )
                                        ON CONFLICT DO NOTHING
                                        RETURNING username, role
                                        """,
                                        (
                                            hash_password(new_account_password),
                                            registration_state["employee_number"],
                                        ),
                                    )
                                    created_account = cursor.fetchone()
                                    if created_account is None:
                                        raise RuntimeError(
                                            "Contact an admin; this account already exists."
                                        )
                            st.session_state.pop("registration_state", None)
                            st.session_state.pop("account_number_checked", None)
                            audit_log("account_created", actor=created_account[0])
                            account_flow_box.success("Account Creation Successful")
                            time.sleep(3)
                            st.session_state.pop("account_flow_mode", None)
                            st.rerun()
                        except (RuntimeError, psycopg.Error) as error:
                            account_flow_box.error(f"Could not create the account: {error}")
    render_site_notice()
    st.stop()

CURRENT_USERNAME = st.session_state["auth_username"]
CURRENT_ROLE = st.session_state["auth_role"]
CURRENT_EMPLOYEE = st.session_state["employee_number"]
IS_SUPERUSER = CURRENT_ROLE == "superuser"
IS_ADMIN = CURRENT_ROLE == "admin"

INACTIVITY_LIMIT_SECONDS = 30 * 60
_now = time.time()
if _now - st.session_state.get("last_activity", _now) > INACTIVITY_LIMIT_SECONDS:
    audit_log("logout_inactivity", actor=CURRENT_USERNAME)
    for key in (
        "auth_username", "auth_role", "employee_number",
        "show_change_password", "last_activity",
    ):
        st.session_state.pop(key, None)
    st.rerun()
st.session_state["last_activity"] = _now


@st.fragment(run_every="60s")
def inactivity_watch():
    # Fragment reruns do not refresh last_activity; once the limit passes, a
    # full rerun reaches the check above and signs the user out.
    if time.time() - st.session_state.get("last_activity", time.time()) > INACTIVITY_LIMIT_SECONDS:
        st.rerun()


inactivity_watch()
CURRENT_CRAFTS = (
    db_query(
        """
        SELECT cc.craft_name
        FROM overtime.craft_coordinators AS cc
        JOIN overtime.user_accounts AS a
          ON a.username = cc.coordinator_username
        WHERE cc.coordinator_username=%s
          AND a.role='admin'
          AND a.is_active
        ORDER BY cc.craft_name
        """,
        (CURRENT_USERNAME,),
    )["craft_name"].tolist()
    if IS_ADMIN
    else []
)
# Foremen admins may handle coverage for every craft; other admins only their own.
COVERAGE_CRAFTS = (
    db_query("SELECT craft_name FROM overtime.crafts ORDER BY craft_name")[
        "craft_name"
    ].tolist()
    if IS_ADMIN and "Foremen" in CURRENT_CRAFTS
    else CURRENT_CRAFTS
)
profile_name = db_query(
    """
    SELECT u.name
    FROM overtime.user_accounts AS a
    LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
    WHERE a.username = %s
    """,
    (CURRENT_USERNAME,),
).iloc[0]["name"]
CURRENT_FIRST_NAME = (
    profile_name.strip().split(maxsplit=1)[0]
    if isinstance(profile_name, str) and profile_name.strip()
    else ROLE_LABELS[CURRENT_ROLE]
)

with st.sidebar:
    st.markdown("### Foreman")
    st.caption(f"Signed in as {CURRENT_USERNAME}")
    if st.button("Change password"):
        st.session_state["show_change_password"] = not st.session_state.get("show_change_password", False)
    if st.button("Log out"):
        audit_log("logout")
        for key in ("auth_username", "auth_role", "employee_number", "show_change_password", "last_activity"):
            st.session_state.pop(key, None)
        st.rerun()

if st.session_state.get("show_change_password"):
    with st.form("change_password_form"):
        current_password = st.text_input("Current password", type="password")
        new_password = st.text_input("New password", type="password")
        confirm_password = st.text_input("Confirm new password", type="password")
        if st.form_submit_button("Update password"):
            password_hash_df = db_query(
                "SELECT password_hash FROM overtime.user_accounts WHERE username = %s",
                (CURRENT_USERNAME,),
            )
            if not verify_password(current_password, password_hash_df.iloc[0]["password_hash"]):
                st.error("Current password is incorrect.")
            elif password_policy_error(
                new_password, st.session_state.get("employee_number") or ""
            ):
                st.error(
                    password_policy_error(
                        new_password, st.session_state.get("employee_number") or ""
                    )
                )
            elif new_password != confirm_password:
                st.error("The new passwords do not match.")
            else:
                with psycopg.connect(DATABASE_URL) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "UPDATE overtime.user_accounts SET password_hash = %s WHERE username = %s",
                            (hash_password(new_password), CURRENT_USERNAME),
                        )
                        cursor.execute(
                            """
                            UPDATE overtime.password_reset_tokens
                            SET used_at = CURRENT_TIMESTAMP
                            WHERE username = %s AND used_at IS NULL
                            """,
                            (CURRENT_USERNAME,),
                        )
                st.success("Password updated.")
                audit_log("password_changed")
                st.session_state["show_change_password"] = False

with st.container(horizontal=True, vertical_alignment="center", gap="small"):
    st.image("assets/nj-transit-logo.png", width=40, alt="NJ TRANSIT logo")
    st.title("NJT Overtime")
st.subheader(
    f"Welcome, {CURRENT_FIRST_NAME}! · Foreman"
)

render_foreman_portal(DATABASE_URL, CURRENT_USERNAME)
render_site_notice()
st.stop()

if CURRENT_ROLE in ("superuser", "admin"):
    page_names = ["Admin Panel", "User Panel", "Job Symbols"]
else:
    page_names = ["User Panel", "Job Symbols"]
pages = dict(zip(page_names, st.tabs(page_names)))


def render_add_employee_form():
    with st.form("add_employee_form"):
        col1, col2 = st.columns(2)
        with col1:
            first_name = st.text_input("First Name").strip()
            last_name = st.text_input("Last Name").strip()
            employee_number = st.text_input("Employee Number").strip()
            job_symbol = st.text_input(
                "Full Job Symbol",
                max_chars=9,
                placeholder="GMV-06-SM",
                key="new_employee_job_symbol",
            )
            phone = st.text_input("Phone Number").strip()
            registration_role = "user"
            if IS_SUPERUSER:
                registration_role = st.selectbox(
                    "Authorization level",
                    list(ROLE_LABELS),
                    index=list(ROLE_LABELS).index("user"),
                    format_func=lambda role: ROLE_LABELS[role].upper(),
                    key="new_employee_registration_role",
                )
        with col2:
            shift = st.selectbox("Shift", SHIFT_OPTIONS)
            email = st.text_input("Email Address").strip()
            notes = st.text_area("Notes")
        submitted = st.form_submit_button("Add Employee")

    job_symbol = normalize_job_symbol(job_symbol)
    craft_prefix_value = job_symbol[:3]
    employee_craft = CRAFT_BY_PREFIX.get(craft_prefix_value, "")
    st.caption(
        "Enter a three-letter prefix, two-digit code, and valid days-off code."
    )
    if submitted:
        employee_name = f"{first_name} {last_name}".strip()
        if not first_name or not last_name or not employee_number or not email:
            st.error(
                "First Name, Last Name, Employee Number, and Email Address are required."
            )
        elif not re.fullmatch(r"\d{6}", employee_number):
            st.error("Employee Number must contain exactly six digits.")
        elif not JOB_SYMBOL_PATTERN.fullmatch(job_symbol):
            st.error(job_symbol_format_error(job_symbol))
        elif not employee_craft:
            st.error(
                f"Craft prefix {craft_prefix_value} is not mapped to a craft. "
                "Ask a Supervisor to configure it."
            )
        elif IS_ADMIN and not IS_SUPERUSER and employee_craft not in CURRENT_CRAFTS:
            st.error("Admins can only add employees to their assigned crafts.")
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            st.error("Enter a valid Email Address.")
        else:
            try:
                with psycopg.connect(DATABASE_URL) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """
                            INSERT INTO overtime.users
                                (employee_number, name, phone, email,
                                 registration_role, craft, shift, job_symbol, notes)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                employee_number,
                                employee_name,
                                phone or None,
                                email,
                                registration_role,
                                employee_craft,
                                shift,
                                job_symbol,
                                notes,
                            ),
                        )
                audit_log("employee_added", employee_number)
                st.success(
                    f"Employee added. They can register with employee number "
                    f"{employee_number} and matching first and last name. Their "
                    f"assigned authorization level is "
                    f"{ROLE_LABELS[registration_role].upper()}."
                )
                st.rerun()
            except psycopg.errors.UniqueViolation:
                st.error("Employee Number or login already exists.")
            except psycopg.Error as error:
                st.error(f"Could not add employee: {error}")


def render_user_permissions():
    accounts_df = db_query(
        """
        SELECT a.username AS "Username", a.role AS "Role",
               a.employee_number AS "Employee #",
               COALESCE(u.name, a.username) AS "Name",
               COALESCE(a.is_active AND u.is_active, a.is_active) AS "Can Log In"
        FROM overtime.user_accounts AS a
        LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
        WHERE %s OR u.craft = ANY(%s)
        ORDER BY a.role, a.username
        """,
        (IS_SUPERUSER, CURRENT_CRAFTS),
    )
    displayed_accounts = accounts_df.loc[
        accounts_df["Role"].isin(["admin", "superuser"]),
        ["Username", "Employee #", "Can Log In"],
    ]
    st.dataframe(
        displayed_accounts,
        column_config={
            "Can Log In": st.column_config.CheckboxColumn(
                "Can Log In",
                disabled=True,
            )
        },
        width="stretch",
        hide_index=True,
        alt="Admin and Supervisor accounts, employee numbers, and login status",
    )

    permission_accounts = accounts_df.loc[
        (accounts_df["Username"] != PROTECTED_SUPERUSER_USERNAME)
        & (accounts_df["Employee #"] != PROTECTED_SUPERUSER_USERNAME)
        & (
            IS_SUPERUSER
            | accounts_df["Role"].isin(["admin", "user"])
        ),
        "Username",
    ].tolist()
    if not permission_accounts:
        st.info("There are no accounts eligible for permission changes.")
        return
    account_display_names = dict(
        zip(accounts_df["Username"], accounts_df["Name"])
    )

    with st.form("set_user_permissions"):
        permission_username = st.selectbox(
            "User (type a name or employee number to search)",
            permission_accounts,
            format_func=lambda username: (
                f"{account_display_names.get(username, username)} ({username})"
            ),
        )
        permission_roles = (
            ["superuser", "admin", "user"] if IS_SUPERUSER else ["user"]
        )
        permission_role = st.selectbox(
            "Permission level",
            permission_roles,
            index=None,
            placeholder="Select a permission level",
            format_func=lambda role: ROLE_LABELS[role],
        )
        permission_submitted = st.form_submit_button("Save permissions")

    if not permission_submitted:
        return

    if permission_role is None:
        st.error("Select a permission level first.")
        return

    permission_error = None
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT role, is_active
                FROM overtime.user_accounts
                WHERE username=%s
                FOR UPDATE
                """,
                (CURRENT_USERNAME,),
            )
            acting_account = cursor.fetchone()
            if (
                acting_account is None
                or not acting_account[1]
                or acting_account[0] not in ("admin", "superuser")
            ):
                permission_error = "Your account is no longer authorized to change permissions."
            else:
                cursor.execute(
                    """
                    SELECT a.role, a.employee_number, u.craft,
                           EXISTS (
                               SELECT 1
                               FROM overtime.craft_coordinators AS cc
                               WHERE cc.coordinator_username=%s
                                 AND cc.craft_name=u.craft
                           ) AS in_assigned_craft
                    FROM overtime.user_accounts AS a
                    LEFT JOIN overtime.users AS u
                      ON u.employee_number = a.employee_number
                    WHERE a.username=%s
                    FOR UPDATE OF a
                    """,
                    (CURRENT_USERNAME, permission_username),
                )
                selected_account = cursor.fetchone()
                if selected_account is None:
                    permission_error = "The selected account no longer exists."
                elif (
                    permission_username == PROTECTED_SUPERUSER_USERNAME
                    or selected_account[1] == PROTECTED_SUPERUSER_USERNAME
                ):
                    permission_error = (
                        f"{PROTECTED_SUPERUSER_USERNAME} is a protected "
                        "Supervisor and cannot be changed."
                    )
                elif (
                    acting_account[0] == "admin"
                    and selected_account[0] == "superuser"
                ):
                    permission_error = "Admins cannot change Supervisor permissions."
                elif (
                    acting_account[0] == "admin"
                    and not selected_account[3]
                ):
                    permission_error = (
                        "Admins can only change permissions for employees in "
                        "their assigned crafts."
                    )
                elif permission_role not in permission_roles:
                    permission_error = "Choose a permission level available to your role."
                else:
                    if (
                        selected_account[0] == "superuser"
                        and acting_account[0] == "superuser"
                    ):
                        cursor.execute(
                            """
                            SELECT username
                            FROM overtime.user_accounts
                            WHERE role='superuser'
                            ORDER BY username
                            FOR UPDATE
                            """
                        )
                        if len(cursor.fetchall()) <= 1:
                            permission_error = (
                                "Promote another account to Supervisor before "
                                "changing the only Supervisor."
                            )
                    if permission_error is None:
                        cursor.execute(
                            """
                            UPDATE overtime.user_accounts
                            SET role=%s
                            WHERE username=%s
                            """,
                            (permission_role, permission_username),
                        )
                        if permission_role == "admin" and selected_account[2]:
                            cursor.execute(
                                """
                                INSERT INTO overtime.craft_coordinators
                                    (craft_name, coordinator_username)
                                VALUES (%s, %s)
                                ON CONFLICT DO NOTHING
                                """,
                                (selected_account[2], permission_username),
                            )
                        elif permission_role != "admin":
                            cursor.execute(
                                """
                                DELETE FROM overtime.craft_coordinators
                                WHERE coordinator_username=%s
                                """,
                                (permission_username,),
                            )
                        if selected_account[1] is not None:
                            cursor.execute(
                                """
                                UPDATE overtime.users
                                SET registration_role=%s
                                WHERE employee_number=%s
                                """,
                                (permission_role, selected_account[1]),
                            )
    if permission_error:
        st.error(permission_error)
    else:
        audit_log("role_changed", f"{permission_username} -> {permission_role}")
        st.success(
            f"{account_display_names[permission_username]} now has "
            f"{ROLE_LABELS[permission_role]} permissions."
        )
        st.rerun()


def render_user_profile():
    profile_df = db_query(
        """
        SELECT name, phone, email, craft, shift, job_symbol
        FROM overtime.users
        WHERE employee_number=%s AND is_active
        """,
        (CURRENT_EMPLOYEE,),
    )
    if profile_df.empty:
        st.error("Your employee record is inactive. Contact an administrator.")
        return

    profile = profile_df.iloc[0]
    name_parts = str(profile["name"] or "").strip().split(maxsplit=1)
    phone_value = "" if pd.isna(profile["phone"]) else str(profile["phone"])
    email_value = "" if pd.isna(profile["email"]) else str(profile["email"])

    st.subheader("Your employee card")
    st.caption(
        f"Employee #{CURRENT_EMPLOYEE}. Your employee number is your login and "
        "can only be changed by a Supervisor. Everything else below you can update."
    )
    symbol_key = f"profile_job_symbol_{CURRENT_EMPLOYEE}"
    if symbol_key not in st.session_state:
        st.session_state[symbol_key] = str(profile["job_symbol"] or "")

    def format_profile_symbol():
        raw = re.sub(r"[^A-Za-z0-9]", "", st.session_state.get(symbol_key, "")).upper()
        parts = [raw[:3], raw[3:5], raw[5:7]]
        st.session_state[symbol_key] = "-".join(p for p in parts if p)

    first_col, last_col = st.columns(2)
    with first_col:
        first_name = st.text_input(
            "First Name",
            value=name_parts[0] if name_parts else "",
        ).strip()
        last_name = st.text_input(
            "Last Name",
            value=name_parts[1] if len(name_parts) > 1 else "",
        ).strip()
        phone = st.text_input("Phone Number", value=phone_value).strip()
        email = st.text_input("Email Address", value=email_value).strip()
    with last_col:
        job_symbol = normalize_job_symbol(
            st.text_input(
                "Job Symbol",
                key=symbol_key,
                max_chars=9,
                placeholder="GMV-04-SS",
                on_change=format_profile_symbol,
                help="Letters and numbers only; dashes are added for you. "
                "Your craft and days off come from the symbol.",
            )
        )
        current_shift = profile["shift"] if profile["shift"] in SHIFT_OPTIONS else None
        shift = st.selectbox(
            "Shift",
            SHIFT_OPTIONS,
            index=SHIFT_OPTIONS.index(current_shift) if current_shift else 0,
        )
    new_craft = CRAFT_BY_PREFIX.get(job_symbol[:3])
    if JOB_SYMBOL_PATTERN.fullmatch(job_symbol) and new_craft:
        days_off_text = DAY_OFF_LABELS[job_symbol[-2:]].split(" (")[0].replace("/", " and ")
        shift_text = re.sub(r"(AM|PM)$", "", str(shift))
        st.caption(
            f"{display_craft(new_craft)} {shift_text} shift off {days_off_text}"
        )
    if st.button("Save my information", type="primary", key="save_own_profile"):
        if not first_name or not last_name:
            st.error("First Name and Last Name are required.")
        elif email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            st.error("Enter a valid Email Address.")
        elif not JOB_SYMBOL_PATTERN.fullmatch(job_symbol):
            st.error(job_symbol_format_error(job_symbol))
        elif new_craft is None or new_craft not in REGISTRATION_CRAFTS:
            st.error("That job symbol prefix is not recognized. Check it and try again.")
        else:
            try:
                with psycopg.connect(DATABASE_URL) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """
                            UPDATE overtime.users
                            SET name=%s, phone=%s, email=%s, job_symbol=%s,
                                craft=%s, shift=%s
                            WHERE employee_number=%s AND is_active
                            """,
                            (
                                f"{first_name} {last_name}",
                                phone or None,
                                email or None,
                                job_symbol,
                                new_craft,
                                shift,
                                CURRENT_EMPLOYEE,
                            ),
                        )
                        cursor.execute(
                            """
                            INSERT INTO overtime.job_symbols
                                (symbol_code, description, associated_craft,
                                 default_shift)
                            VALUES (%s, 'Added by employee', %s, %s)
                            ON CONFLICT (symbol_code) DO NOTHING
                            """,
                            (job_symbol, new_craft, shift),
                        )
                audit_log("profile_updated", job_symbol, actor=CURRENT_USERNAME)
                st.success("Your information has been updated.")
                st.rerun()
            except psycopg.Error as error:
                st.error(f"Could not update your information: {error}")


def employee_shift_schedule_label(job_symbol, base_shift, shift_overrides):
    normalized_symbol = normalize_job_symbol(str(job_symbol or ""))
    days_off = set()
    if JOB_SYMBOL_PATTERN.fullmatch(normalized_symbol):
        days_off = set(
            DAY_OFF_LABELS[normalized_symbol[-2:]]
            .split(" (", maxsplit=1)[0]
            .split("/")
        )
    shift_overrides = shift_overrides if isinstance(shift_overrides, dict) else {}
    shift_days = {}
    for weekday in AVAILABILITY_DAYS:
        shift = (
            "Off"
            if weekday in days_off
            else shift_overrides.get(weekday, base_shift)
        )
        shift_days.setdefault(shift, []).append(weekday[:3])
    return "; ".join(
        f"{shift}: {', '.join(weekdays)}"
        for shift, weekdays in shift_days.items()
    )


EMPLOYEE_SELECT_LIMIT = 5


def render_delete_employee():
    if not IS_SUPERUSER:
        return
    delete_expander = st.expander(
        "Delete employee",
        expanded=False,
        key="delete_employee_expander",
        on_change="rerun",
    )
    if not delete_expander.open:
        return
    with delete_expander:
        employees = db_query(
            """
            SELECT employee_number, name, craft, job_symbol, is_active
            FROM overtime.users
            ORDER BY name, employee_number
            """
        )
        if employees.empty:
            st.info("There are no employee records to delete.")
            return
        employee_labels = {
            row["employee_number"]: (
                f"{row['name']} · #{row['employee_number']}"
                + ("" if row["is_active"] else " (inactive)")
            )
            for _, row in employees.iterrows()
        }
        selected_employee_number = st.selectbox(
            "Employee to delete",
            list(employee_labels),
            index=None,
            placeholder="Search by name or employee number",
            format_func=lambda value: employee_labels[value],
            key="delete_employee_selection",
            on_change=st.session_state.update,
            args=({"confirm_employee_delete": False},),
        )
        if selected_employee_number is None:
            return
        employee = employees.loc[
            employees["employee_number"] == selected_employee_number
        ].iloc[0]
        target_account = db_query(
            """
            SELECT username, role
            FROM overtime.user_accounts
            WHERE employee_number=%s
            """,
            (selected_employee_number,),
        )
        with st.container(border=True):
            st.write(f"**{employee['name']}** · #{selected_employee_number}")
            st.write(f"{display_craft(employee['craft'])} · {employee['job_symbol']}")
            st.caption("Active employee" if employee["is_active"] else "Inactive employee")
            if target_account.empty:
                st.caption("No login account")
            else:
                st.caption(
                    f"Login: {target_account.iloc[0]['username']} · "
                    f"{ROLE_LABELS[target_account.iloc[0]['role']]}"
                )
        if selected_employee_number == PROTECTED_SUPERUSER_USERNAME or (
            not target_account.empty
            and target_account.iloc[0]["username"] == PROTECTED_SUPERUSER_USERNAME
        ):
            st.error(
                f"{PROTECTED_SUPERUSER_USERNAME} is protected and cannot be deleted."
            )
            return
        if selected_employee_number == CURRENT_EMPLOYEE or (
            not target_account.empty
            and target_account.iloc[0]["username"] == CURRENT_USERNAME
        ):
            st.error("You cannot permanently delete your own account.")
            return
        if (
            not target_account.empty
            and target_account.iloc[0]["role"] == "superuser"
            and db_query(
                "SELECT COUNT(*) AS count FROM overtime.user_accounts WHERE role='superuser'"
            ).iloc[0]["count"] <= 1
        ):
            st.error(
                "Promote another account to Supervisor before deleting the only Supervisor."
            )
            return
        st.warning(
            "This permanently deletes the employee, their login, and their "
            "request history. This cannot be undone. Employees referenced by "
            "coverage or administrative history may not be deletable."
        )
        confirm_delete = st.checkbox(
            f"Permanently delete {employee['name']} (#{selected_employee_number}) "
            "and their login and requests",
            key="confirm_employee_delete",
        )
        if st.button(
            "Permanently delete employee",
            type="primary",
            disabled=not confirm_delete,
            key="delete_employee_confirmed",
        ):
            try:
                db_execute(
                    "DELETE FROM overtime.users WHERE employee_number=%s",
                    (selected_employee_number,),
                )
            except psycopg.errors.ForeignKeyViolation:
                st.error(
                    "This employee cannot be deleted because coverage or administrative "
                    "history references them. No records were deleted."
                )
            except psycopg.Error as error:
                st.error(f"Could not delete employee: {error}")
            else:
                audit_log("employee_deleted", selected_employee_number)
                st.success("Employee, login, and associated requests permanently deleted.")
                st.rerun()


def render_employee_job_symbols():
    st.subheader("Employee Job Symbols")
    st.caption(
        "Search employees by name or employee number. Job symbols use "
        "XXX-00-XX format, with the days-off code at the end."
    )
    employees_df = db_query(
        """
        SELECT u.employee_number, u.name, u.job_symbol, u.craft, u.is_active,
               u.shift, u.phone, u.email, u.notes,
               COALESCE(s.overrides, '{}'::jsonb) AS shift_overrides,
               COALESCE(
                   (SELECT string_agg(a.username, ' ')
                    FROM overtime.user_accounts AS a
                    WHERE a.employee_number = u.employee_number),
                   ''
               ) AS usernames,
               COALESCE(
                   (SELECT CASE a.role WHEN 'superuser' THEN 'Supervisor'
                                       WHEN 'admin' THEN 'Admin'
                                       ELSE 'User' END
                    FROM overtime.user_accounts AS a
                    WHERE a.employee_number = u.employee_number
                    LIMIT 1),
                   'No account'
               ) AS level
        FROM overtime.users AS u
        LEFT JOIN LATERAL (
            SELECT jsonb_object_agg(weekday, shift) AS overrides
            FROM overtime.employee_shift_overrides
            WHERE employee_number=u.employee_number
        ) AS s ON TRUE
        WHERE (%s OR u.craft = ANY(%s))
        ORDER BY name, employee_number
        """,
        (IS_SUPERUSER, CURRENT_CRAFTS),
    )
    if employees_df.empty:
        if IS_ADMIN and not CURRENT_CRAFTS:
            st.info(
                "No crafts are assigned to your Admin account. Contact a "
                "Supervisor to configure your craft coverage."
            )
        else:
            st.info("There are no employee records to configure.")
        return

    search_text = st.text_input(
        "Search employees",
        placeholder="Name, username, employee number, job symbol, or craft",
        key="job_symbol_employee_search",
    ).strip()
    filtered_df = employees_df
    if search_text:
        searchable_values = (
            employees_df[
                ["name", "usernames", "employee_number", "job_symbol", "craft", "level"]
            ]
            .fillna("")
            .astype(str)
            .agg(" ".join, axis=1)
        )
        filtered_df = employees_df.loc[
            searchable_values.str.contains(
                re.escape(search_text),
                case=False,
                na=False,
            )
        ]

    if filtered_df.empty:
        st.info("No employees match that search.")
        return

    display_df = filtered_df[
        [
            "name",
            "employee_number",
            "craft",
            "level",
            "job_symbol",
            "shift",
            "shift_overrides",
        ]
    ].copy()
    display_df["days_off"] = display_df["job_symbol"].map(
        lambda symbol: (
            DAY_OFF_LABELS[normalize_job_symbol(str(symbol))[-2:]]
            if JOB_SYMBOL_PATTERN.fullmatch(normalize_job_symbol(str(symbol)))
            else "Needs configuration"
        )
    )
    display_df["work_schedule"] = display_df.apply(
        lambda row: employee_shift_schedule_label(
            row["job_symbol"],
            row["shift"],
            row["shift_overrides"],
        ),
        axis=1,
    )
    display_df = display_df.rename(
        columns={
            "name": "Name",
            "employee_number": "Employee Number",
            "craft": "Craft",
            "level": "Level",
            "job_symbol": "Job Symbol",
            "days_off": "Days Off",
            "work_schedule": "Work Schedule",
        }
    )
    display_df = display_df.drop(columns=["shift", "shift_overrides"])
    if not search_text:
        st.info("Start typing to find an employee.")
        return

    selectable = len(display_df) <= EMPLOYEE_SELECT_LIMIT
    st.caption(
        f"{len(display_df)} match(es). "
        + (
            "Click a row to configure that employee."
            if selectable
            else f"Narrow the search to {EMPLOYEE_SELECT_LIMIT} or fewer to select one."
        )
    )
    table_event = st.dataframe(
        display_df,
        width="stretch",
        hide_index=True,
        alt="Employee names, employee numbers, job symbols, days off, status, and work schedules",
        key=f"job_symbol_results_{search_text}",
        on_select="rerun" if selectable else "ignore",
        selection_mode="single-row",
    )
    if not selectable:
        return
    selected_rows = table_event.selection.rows if table_event else []
    if len(display_df) == 1:
        selected_rows = [0]
    if not selected_rows:
        return
    selected_employee_number = filtered_df.iloc[selected_rows[0]][
        "employee_number"
    ]
    current_employee = employees_df.loc[
        employees_df["employee_number"] == selected_employee_number
    ].iloc[0]
    current_name_parts = str(current_employee["name"]).strip().split(maxsplit=1)
    current_symbol = normalize_job_symbol(str(current_employee["job_symbol"] or ""))
    current_base = current_symbol[:6]
    if not JOB_SYMBOL_BASE_PATTERN.fullmatch(current_base):
        current_base = ""
    current_days_off = (
        current_symbol[-2:]
        if JOB_SYMBOL_PATTERN.fullmatch(current_symbol)
        else None
    )

    with st.form(f"employee_job_symbol_form_{selected_employee_number}"):
        first_col, last_col = st.columns(2)
        with first_col:
            first_name = st.text_input(
                "First Name",
                value=current_name_parts[0] if current_name_parts else "",
                key=f"job_symbol_first_name_{selected_employee_number}",
            ).strip()
            last_name = st.text_input(
                "Last Name",
                value=(
                    current_name_parts[1]
                    if len(current_name_parts) > 1
                    else ""
                ),
                key=f"job_symbol_last_name_{selected_employee_number}",
            ).strip()
            employee_number = st.text_input(
                "Employee Number",
                value=str(selected_employee_number),
                max_chars=20,
                disabled=not IS_SUPERUSER,
                key=f"job_symbol_employee_number_{selected_employee_number}",
            ).strip()
        with last_col:
            job_symbol_base = normalize_job_symbol(
                st.text_input(
                    "Job Symbol prefix and code",
                    value=current_base,
                    max_chars=6,
                    placeholder="GMV-06",
                    key=f"job_symbol_base_{selected_employee_number}",
                )
            )
            days_off = st.selectbox(
                "Days Off",
                list(DAY_OFF_OPTIONS.values()),
                index=(
                    list(DAY_OFF_OPTIONS.values()).index(current_days_off)
                    if current_days_off in DAY_OFF_OPTIONS.values()
                    else None
                ),
                placeholder="Select days off",
                format_func=lambda code: DAY_OFF_LABELS[code],
                key=f"job_symbol_days_off_{selected_employee_number}",
            )
        edit_phone = st.text_input(
            "Phone Number",
            value="" if pd.isna(current_employee["phone"]) else str(current_employee["phone"]),
            key=f"job_symbol_phone_{selected_employee_number}",
        ).strip()
        edit_email = st.text_input(
            "Email Address",
            value="" if pd.isna(current_employee["email"]) else str(current_employee["email"]),
            key=f"job_symbol_email_{selected_employee_number}",
        ).strip()
        edit_notes = st.text_area(
            "Notes",
            value="" if pd.isna(current_employee["notes"]) else str(current_employee["notes"]),
            key=f"job_symbol_notes_{selected_employee_number}",
        )
        submitted = st.form_submit_button("Save employee configuration")

    current_overrides = current_employee["shift_overrides"]
    if not isinstance(current_overrides, dict):
        current_overrides = {}
    st.markdown("#### Work shift schedule")
    st.caption(
        "Set the regular shift, then use Split shift for weekdays assigned "
        "to a different shift. Days off still come from the job-symbol code."
    )
    schedule_days_off_code = (
        st.session_state.get(
            f"job_symbol_days_off_{selected_employee_number}"
        )
        or current_days_off
    )
    schedule_days_off_label = DAY_OFF_LABELS.get(
        schedule_days_off_code,
        "",
    )
    schedule_days_off = (
        set(
            schedule_days_off_label.split(" (", maxsplit=1)[0].split("/")
        )
        if schedule_days_off_label
        else set()
    )
    available_schedule_days = [
        weekday
        for weekday in AVAILABILITY_DAYS
        if weekday not in schedule_days_off
    ]
    current_base_shift = current_employee["shift"]
    base_shift = st.selectbox(
        "Regular shift",
        SHIFT_OPTIONS,
        index=(
            SHIFT_OPTIONS.index(current_base_shift)
            if current_base_shift in SHIFT_OPTIONS
            else 0
        ),
        key=f"job_symbol_regular_shift_{selected_employee_number}",
    )
    split_shift = st.checkbox(
        "Split shift",
        value=bool(current_overrides),
        key=f"job_symbol_split_shift_{selected_employee_number}",
    )
    selected_override_days = []
    override_shifts = {}
    if split_shift:
        selected_override_days = st.multiselect(
            "Days with a different shift",
            available_schedule_days,
            default=[
                day
                for day in available_schedule_days
                if day in current_overrides
            ],
            key=f"job_symbol_split_days_{selected_employee_number}",
        )
        for weekday in AVAILABILITY_DAYS:
            if weekday not in selected_override_days:
                continue
            shift_options = [
                shift for shift in SHIFT_OPTIONS if shift != base_shift
            ]
            existing_shift = current_overrides.get(weekday)
            override_shifts[weekday] = st.selectbox(
                f"{weekday} shift",
                shift_options,
                index=(
                    shift_options.index(existing_shift)
                    if existing_shift in shift_options
                    else None
                ),
                placeholder="Select shift",
                key=(
                    f"job_symbol_split_shift_{selected_employee_number}_"
                    f"{weekday}"
                ),
            )
    if st.button(
        "Save work shift schedule",
        key=f"save_work_shift_schedule_{selected_employee_number}",
    ):
        if not split_shift:
            selected_override_days = []
            override_shifts = {}
        if any(day in schedule_days_off for day in selected_override_days):
            st.error("A day off cannot be assigned a work shift.")
        elif any(
            weekday not in override_shifts
            or override_shifts[weekday] not in SHIFT_OPTIONS
            for weekday in selected_override_days
        ):
            st.error("Choose a shift for each selected split-shift day.")
        else:
            try:
                with psycopg.connect(DATABASE_URL) as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """
                            UPDATE overtime.users AS employee
                            SET shift=%s
                            WHERE employee.employee_number=%s
                              AND (
                                  %s
                                  OR (
                                      employee.is_active
                                      AND EXISTS (
                                          SELECT 1
                                          FROM overtime.craft_coordinators AS cc
                                          WHERE cc.craft_name=employee.craft
                                            AND cc.coordinator_username=%s
                                      )
                                  )
                              )
                            """,
                            (
                                base_shift,
                                selected_employee_number,
                                IS_SUPERUSER,
                                CURRENT_USERNAME,
                            ),
                        )
                        employee_exists = cursor.rowcount > 0
                        if employee_exists:
                            cursor.execute(
                                """
                                DELETE FROM overtime.employee_shift_overrides
                                WHERE employee_number=%s
                                """,
                                (selected_employee_number,),
                            )
                            if split_shift and selected_override_days:
                                cursor.executemany(
                                    """
                                    INSERT INTO overtime.employee_shift_overrides
                                        (employee_number, weekday, shift)
                                    VALUES (%s, %s, %s)
                                    """,
                                    [
                                        (
                                            selected_employee_number,
                                            weekday,
                                            override_shifts[weekday],
                                        )
                                        for weekday in selected_override_days
                                    ],
                                )
                if employee_exists:
                    st.success("Work shift schedule saved.")
                    st.rerun()
                st.error("The selected employee record no longer exists.")
            except psycopg.Error as error:
                st.error(f"Could not save work shift schedule: {error}")

    if IS_SUPERUSER:
        with st.expander("Account permission level", expanded=False):
            account_row = db_query(
                "SELECT username, role FROM overtime.user_accounts "
                "WHERE employee_number=%s",
                (selected_employee_number,),
            )
            if account_row.empty:
                st.info(
                    "This employee has no account yet. They must use Create "
                    "Account on the sign-in page before permissions can be set."
                )
            else:
                account_username = account_row.iloc[0]["username"]
                account_role = account_row.iloc[0]["role"]
                st.write(f"Current level: **{ROLE_LABELS[account_role]}**")
                if (
                    selected_employee_number == PROTECTED_SUPERUSER_USERNAME
                    or account_username == PROTECTED_SUPERUSER_USERNAME
                ):
                    st.caption("This is the protected Supervisor account.")
                elif account_username == CURRENT_USERNAME:
                    st.caption("You cannot change your own permission level.")
                else:
                    role_options = ["superuser", "admin", "user"]
                    new_role = st.selectbox(
                        "New permission level",
                        role_options,
                        index=role_options.index(account_role),
                        format_func=lambda role: ROLE_LABELS[role],
                        key=f"employee_role_{selected_employee_number}",
                    )
                    confirm_role = st.checkbox(
                        f"Change {current_employee['name']} to "
                        f"{ROLE_LABELS[new_role]}?",
                        key=f"confirm_employee_role_{selected_employee_number}",
                    )
                    if st.button(
                        "Save permission level",
                        disabled=not confirm_role or new_role == account_role,
                        key=f"save_employee_role_{selected_employee_number}",
                    ):
                        db_execute(
                            "UPDATE overtime.user_accounts SET role=%s "
                            "WHERE username=%s",
                            (new_role, account_username),
                        )
                        db_execute(
                            "UPDATE overtime.users SET registration_role=%s "
                            "WHERE employee_number=%s",
                            (new_role, selected_employee_number),
                        )
                        audit_log(
                            "role_changed", f"{account_username} -> {new_role}"
                        )
                        st.success(
                            f"{current_employee['name']} now has "
                            f"{ROLE_LABELS[new_role]} permissions."
                        )
                        st.rerun()

    if not submitted:
        return

    employee_name = f"{first_name} {last_name}".strip()
    if not IS_SUPERUSER:
        employee_number = str(selected_employee_number)
    job_symbol = f"{job_symbol_base}-{days_off}" if days_off else ""
    craft = CRAFT_BY_PREFIX.get(job_symbol_base[:3])
    if not first_name or not last_name:
        st.error("First Name and Last Name are required.")
    elif (
        employee_number != str(selected_employee_number)
        and not re.fullmatch(r"\d{6}", employee_number)
    ):
        st.error("A changed Employee Number must contain exactly six digits.")
    elif not JOB_SYMBOL_BASE_PATTERN.fullmatch(job_symbol_base):
        st.error("Job Symbol must contain three letters and a two-digit code, such as GMV-06.")
    elif days_off not in DAY_OFF_LABELS:
        st.error("Select a valid Days Off option.")
    elif not JOB_SYMBOL_PATTERN.fullmatch(job_symbol):
        st.error(job_symbol_format_error(job_symbol))
    elif craft is None:
        st.error(
            f"Craft prefix {job_symbol_base[:3]} is not mapped to a craft. "
            "Ask a Supervisor to configure it."
        )
    elif edit_email and not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+", edit_email
    ):
        st.error("Enter a valid Email Address.")
    elif IS_ADMIN and craft not in CURRENT_CRAFTS:
        st.error(
            "Admins can only assign job symbols from their assigned crafts."
        )
    elif not db_query(
        """
        SELECT 1
        FROM overtime.users
        WHERE employee_number=%s AND employee_number<>%s
        """,
        (employee_number, selected_employee_number),
    ).empty:
        st.error("That Employee Number is already assigned to another employee.")
    else:
        try:
            with psycopg.connect(DATABASE_URL) as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE overtime.users AS employee
                        SET employee_number=%s, name=%s, craft=%s, job_symbol=%s,
                            phone=%s, email=%s, notes=%s
                        WHERE employee.employee_number=%s
                          AND (
                              %s
                              OR (
                                  employee.is_active
                                  AND EXISTS (
                                      SELECT 1
                                      FROM overtime.craft_coordinators AS current_cc
                                      WHERE current_cc.craft_name=employee.craft
                                        AND current_cc.coordinator_username=%s
                                  )
                                  AND EXISTS (
                                      SELECT 1
                                      FROM overtime.craft_coordinators AS target_cc
                                      WHERE target_cc.craft_name=%s
                                        AND target_cc.coordinator_username=%s
                                  )
                              )
                          )
                        """,
                        (
                            employee_number,
                            employee_name,
                            craft,
                            job_symbol,
                            edit_phone or None,
                            edit_email or None,
                            edit_notes,
                            selected_employee_number,
                            IS_SUPERUSER,
                            CURRENT_USERNAME,
                            craft,
                            CURRENT_USERNAME,
                        ),
                    )
                    employee_updated = cursor.rowcount > 0
                    if employee_updated:
                        cursor.execute(
                            """
                            INSERT INTO overtime.job_symbols
                                (symbol_code, description, associated_craft,
                                 default_shift)
                            VALUES (%s, 'Added from employee record', %s, %s)
                            ON CONFLICT (symbol_code) DO NOTHING
                            """,
                            (job_symbol, craft, base_shift),
                        )
            if employee_updated:
                st.success("Employee configuration saved.")
                st.rerun()
            else:
                st.error(
                    "The employee is no longer in your assigned crafts or "
                    "is no longer active."
                )
        except psycopg.errors.UniqueViolation:
            st.error("That Employee Number is already assigned to another employee.")
        except psycopg.Error as error:
            st.error(f"Could not save employee configuration: {error}")


def render_job_symbol_catalog():
    st.subheader("Job Symbols in use")
    st.caption(
        "New symbols are added automatically when an employee is created or "
        "edited. Use this list only to remove symbols nobody uses."
    )
    symbols_df = db_query(
        """
        SELECT symbol_code AS "Symbol",
               description AS "Description",
               associated_craft AS "Craft",
               default_shift AS "Shift",
               (SELECT COUNT(*) FROM overtime.users AS u
                WHERE u.job_symbol = overtime.job_symbols.symbol_code)
                   AS "Employees"
        FROM overtime.job_symbols
        ORDER BY symbol_code
        """
    )
    if symbols_df.empty:
        st.caption("No job symbols configured.")
        return

    st.caption(
        "Select one or more rows to delete. Symbols assigned to an employee "
        "cannot be deleted."
    )
    selection = st.dataframe(
        symbols_df,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="multi-row",
        key="job_symbol_catalog_table",
        alt="Job symbol catalog. Select rows to delete.",
    )
    selected_rows = selection.selection.rows
    selected_df = symbols_df.iloc[
        [index for index in selected_rows if index < len(symbols_df)]
    ]
    if not selected_df.empty:
        in_use_df = selected_df[selected_df["Employees"] > 0]
        deletable = selected_df[selected_df["Employees"] == 0]["Symbol"].tolist()
        if not in_use_df.empty:
            st.warning(
                "These selected symbols are assigned to employees and will be "
                "kept: " + ", ".join(in_use_df["Symbol"].tolist())
            )
        if deletable:
            st.write("Will be permanently deleted: " + ", ".join(deletable))
            confirm_symbol_delete = st.checkbox(
                "Are you sure? This is permanent.",
                key="confirm_job_symbol_delete",
            )
            if st.button(
                f"Delete {len(deletable)} selected job symbol(s)",
                type="primary",
                disabled=not confirm_symbol_delete,
                key="delete_selected_job_symbols",
            ):
                # Re-check inside the statement so a symbol assigned since the page loaded is kept.
                db_execute(
                    """
                    DELETE FROM overtime.job_symbols AS s
                    WHERE s.symbol_code = ANY(%s)
                      AND NOT EXISTS (
                          SELECT 1 FROM overtime.users AS u
                          WHERE u.job_symbol = s.symbol_code
                      )
                    """,
                    (deletable,),
                )
                audit_log("job_symbols_deleted", ", ".join(deletable))
                st.session_state.pop("job_symbol_catalog_table", None)
                st.session_state["confirm_job_symbol_delete"] = False
                st.success("Selected job symbols permanently deleted.")
                st.rerun()


def render_craft_coordinator_management():
    accounts_df = db_query(
        """
        SELECT a.username AS "Username", a.role AS "Role",
               COALESCE(u.name, a.username) AS "Name",
               COALESCE(a.is_active AND u.is_active, a.is_active) AS "Can Log In"
        FROM overtime.user_accounts AS a
        LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
        ORDER BY a.role, a.username
        """
    )
    account_labels = {
        row["Username"]: (
            f'{row["Username"]} — {row["Name"]} ({ROLE_LABELS[row["Role"]]})'
        )
        for _, row in accounts_df.iterrows()
    }
    st.caption(
        "Assign one or more Admins to each craft. Admins can only "
        "manage employees in their assigned crafts."
    )
    craft_options = (
        db_query(
            "SELECT craft_name FROM overtime.crafts ORDER BY craft_name"
        )["craft_name"].tolist()
        if IS_SUPERUSER
        else CURRENT_CRAFTS
    )
    profile_name
    active_admins = accounts_df.loc[
        (accounts_df["Role"] == "admin") & accounts_df["Can Log In"],
        "Username",
    ].tolist()
    coordinator_assignments = db_query(
        """
        SELECT cc.craft_name AS "Craft",
               cc.coordinator_username AS "Username",
               COALESCE(u.name, cc.coordinator_username) AS "Coordinator"
        FROM overtime.craft_coordinators AS cc
        JOIN overtime.user_accounts AS a
          ON a.username = cc.coordinator_username
        LEFT JOIN overtime.users AS u ON u.employee_number = a.employee_number
        WHERE %s OR cc.coordinator_username=%s
        ORDER BY cc.craft_name, COALESCE(u.name, cc.coordinator_username)
        """,
        (IS_SUPERUSER, CURRENT_USERNAME),
    )
    if coordinator_assignments.empty:
        st.info("No overtime coordinators have been assigned.")
    else:
        st.dataframe(
            coordinator_assignments.drop(columns=["Username"]),
            width="stretch",
            hide_index=True,
        )

    if not craft_options and IS_ADMIN:
        st.info(
            "No crafts are assigned to your Admin account. Contact a Supervisor "
            "to configure your craft coverage."
        )
    elif not craft_options:
        st.info("Add a craft before assigning an overtime coordinator.")
    elif IS_ADMIN:
        st.info("Only a Supervisor can create Admins.")
    else:
        assignment_craft = st.selectbox(
            "Craft",
            craft_options,
            key="coordinator_assignment_craft",
        )
        candidates = db_query(
            """
            SELECT a.username AS "Username", a.role AS "Role",
                   u.name AS "Name", u.employee_number AS "Employee"
            FROM overtime.user_accounts AS a
            JOIN overtime.users AS u ON u.employee_number=a.employee_number
            WHERE a.is_active AND u.is_active AND u.craft=%s
              AND a.role IN ('user', 'admin')
              AND a.username<>%s
            ORDER BY u.name
            """,
            (assignment_craft, PROTECTED_SUPERUSER_USERNAME),
        )
        candidate_labels = {
            row["Username"]: f"{row['Name']} (#{row['Employee']})"
            + (" · Admin" if row["Role"] == "admin" else "")
            for _, row in candidates.iterrows()
        }
        if candidates.empty:
            st.info(f"No active employees with an account in {assignment_craft}.")
        no_account = db_query(
            """
            SELECT u.name, u.employee_number
            FROM overtime.users AS u
            WHERE u.is_active AND u.craft=%s
              AND NOT EXISTS (
                  SELECT 1 FROM overtime.user_accounts AS a
                  WHERE a.employee_number=u.employee_number
              )
            ORDER BY u.name
            """,
            (assignment_craft,),
        )
        if not no_account.empty:
            st.caption(
                "Not listed because they have not created an account yet: "
                + ", ".join(
                    f"{row['name']} (#{row['employee_number']})"
                    for _, row in no_account.iterrows()
                )
                + ". They need to use Create Account on the sign-in page first."
            )
        with st.form("assign_craft_coordinator"):
            assignment_coordinator = st.selectbox(
                "Employee to make Admin for this craft (type to search)",
                list(candidate_labels),
                format_func=lambda username: candidate_labels[username],
                index=None,
                placeholder="Search by name or employee number",
                key=f"coordinator_assignment_admin_{assignment_craft}",
            )
            if st.form_submit_button("Create Admin"):
                assignment_error = None
                if assignment_coordinator is None:
                    assignment_error = "Choose an employee."
                with psycopg.connect(DATABASE_URL) as conn:
                    with conn.cursor() as cursor:
                        if assignment_error is None and IS_ADMIN:
                            cursor.execute(
                                """
                                SELECT 1
                                FROM overtime.craft_coordinators AS cc
                                JOIN overtime.user_accounts AS actor
                                  ON actor.username=cc.coordinator_username
                                WHERE cc.craft_name=%s
                                  AND cc.coordinator_username=%s
                                  AND actor.role='admin'
                                  AND actor.is_active
                                FOR UPDATE OF cc
                                """,
                                (assignment_craft, CURRENT_USERNAME),
                            )
                            if cursor.fetchone() is None:
                                assignment_error = (
                                    "Admins can only reassign crafts currently "
                                    "assigned to them."
                                )
                        if assignment_error is None:
                            cursor.execute(
                                """
                                UPDATE overtime.user_accounts AS a
                                SET role='admin'
                                FROM overtime.users AS u
                                WHERE a.username=%s AND a.is_active
                                  AND a.role IN ('user', 'admin')
                                  AND u.employee_number=a.employee_number
                                  AND u.craft=%s
                                RETURNING a.username
                                """,
                                (assignment_coordinator, assignment_craft),
                            )
                            if cursor.fetchone() is None:
                                assignment_error = (
                                    "Choose an active employee in this craft."
                                )
                        if assignment_error is None:
                            cursor.execute(
                                """
                                INSERT INTO overtime.craft_coordinators
                                    (craft_name, coordinator_username)
                                VALUES (%s, %s)
                                ON CONFLICT (craft_name, coordinator_username)
                                DO NOTHING
                                """,
                                (assignment_craft, assignment_coordinator),
                            )
                if assignment_error:
                    st.error(assignment_error)
                else:
                    audit_log(
                        "admin_created",
                        f"{assignment_coordinator} for {assignment_craft}",
                        actor=CURRENT_USERNAME,
                    )
                    st.success("Admin created and assigned to the craft.")
                    st.rerun()

    if not coordinator_assignments.empty:
        assignment_labels = {
            index: f"{row['Craft']} — {row['Coordinator']}"
            for index, row in coordinator_assignments.iterrows()
        }
        with st.form("remove_craft_coordinator"):
            assignment_to_remove = st.selectbox(
                "Admin assignment to remove",
                list(assignment_labels),
                format_func=lambda index: assignment_labels[index],
                key="coordinator_unassignment_choice",
            )
            if st.form_submit_button("Remove Admin from craft"):
                removed = coordinator_assignments.loc[assignment_to_remove]
                if IS_ADMIN and removed["Username"] != CURRENT_USERNAME:
                    st.error("Admins can only remove their own assignment.")
                else:
                    db_execute(
                        """
                        DELETE FROM overtime.craft_coordinators
                        WHERE craft_name=%s AND coordinator_username=%s
                        """,
                        (removed["Craft"], removed["Username"]),
                    )
                    st.success(
                        "Admin removed from the craft. Their Admin role is "
                        "unchanged; change it under Set User Permissions."
                    )
                    st.rerun()


def render_coverage_notifications():
    notifications = db_query(
        """
        SELECT id, message, created_at
        FROM overtime.coverage_notifications
        WHERE username=%s AND read_at IS NULL
        ORDER BY created_at DESC
        LIMIT 20
        """,
        (CURRENT_USERNAME,),
    )
    if notifications.empty:
        return
    with st.expander(f"Notifications ({len(notifications)})", expanded=True):
        for _, notification in notifications.iterrows():
            with st.container(border=True):
                st.write(notification["message"])
                st.caption(
                    pd.to_datetime(notification["created_at"]).strftime(
                        "%b %d, %Y %I:%M %p"
                    )
                )
                if st.button(
                    "Mark as read",
                    key=f"read_coverage_notification_{notification['id']}",
                ):
                    db_execute(
                        """
                        UPDATE overtime.coverage_notifications
                        SET read_at=CURRENT_TIMESTAMP
                        WHERE id=%s AND username=%s AND read_at IS NULL
                        """,
                        (notification["id"], CURRENT_USERNAME),
                    )
                    st.rerun()


def render_coverage_responses():
    if CURRENT_EMPLOYEE is None:
        return
    assignments = db_query(
        """
        SELECT s.work_date AS "Date", s.shift AS "Shift",
               s.craft AS "Craft", s.job_symbol AS "Job Symbol",
               cover.name AS "Assigned cover"
        FROM overtime.coverage_slots AS s
        JOIN overtime.coverage_absences AS ca ON ca.id=s.absence_id
        JOIN overtime.coverage_offers AS o ON o.id=s.assigned_offer_id
        JOIN overtime.users AS cover ON cover.employee_number=o.employee_number
        WHERE s.employee_number=%s AND s.status='covered'
          AND ca.status='active' AND o.status='accepted'
        ORDER BY s.work_date, s.shift
        """,
        (CURRENT_EMPLOYEE,),
    )
    if not assignments.empty:
        st.subheader("Coverage assigned for your job")
        for _, assignment in assignments.iterrows():
            st.write(
                f"{assignment['Date']:%A, %b %d, %Y} · {assignment['Shift']} · "
                f"{display_craft(assignment['Craft'])} · "
                f"{assignment['Job Symbol']} · "
                f"Covered by {assignment['Assigned cover']}"
            )
    accepted_by_me = db_query(
        """
        SELECT o.id AS "Offer", s.work_date AS "Date", s.shift AS "Shift",
               s.craft AS "Craft", s.job_symbol AS "Job Symbol",
               target.name AS "Covering for", extra.reason AS "Extra reason",
               extra.requested_by AS "Requested by"
        FROM overtime.coverage_offers AS o
        JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
        LEFT JOIN overtime.extra_staffing_requests AS extra ON extra.id=s.extra_request_id
        LEFT JOIN overtime.users AS target
          ON target.employee_number=s.employee_number
        WHERE o.employee_number=%s AND o.status='accepted'
          AND s.work_date >= CURRENT_DATE
        ORDER BY s.work_date, s.shift
        """,
        (CURRENT_EMPLOYEE,),
    )
    if not accepted_by_me.empty:
        st.subheader("Overtime you claimed")
        for _, accepted in accepted_by_me.iterrows():
            with st.container(border=True):
                assignment_description = (
                    f"Extra staffing · {accepted['Extra reason']}  \n"
                    f"Requested by: {accepted['Requested by']}"
                    if pd.notna(accepted["Extra reason"])
                    else f"job {accepted['Job Symbol']}  \n"
                    f"Covering for {short_name(accepted['Covering for'])}"
                )
                st.markdown(
                    f"**{accepted['Date']:%A, %B %d} · {accepted['Shift']} shift**  \n"
                    f"{display_craft(accepted['Craft'])} · {assignment_description}"
                )
                if st.button(
                    "Cancel my acceptance",
                    key=f"coverage_withdraw_{accepted['Offer']}",
                    help="The job goes back to the Admin as needing coverage. "
                    "The hours stay in your overtime balance.",
                ):
                    try:
                        withdraw_accepted_offer(
                            DATABASE_URL,
                            offer_id=int(accepted["Offer"]),
                            employee_number=CURRENT_EMPLOYEE,
                        )
                        st.info("Cancelled. The Admin has been told it needs coverage again.")
                        st.rerun()
                    except (ValueError, PermissionError, psycopg.Error) as error:
                        st.error(f"Could not cancel: {error}")
    offers = db_query(
        """
        SELECT o.id AS "Offer", s.work_date AS "Date", s.shift AS "Shift",
               s.craft AS "Craft", s.job_symbol AS "Job Symbol",
               target.name AS "Covering for", ca.reason AS "Reason",
               extra.reason AS "Extra reason", extra.requested_by AS "Requested by"
        FROM overtime.coverage_offers AS o
        JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
        LEFT JOIN overtime.coverage_absences AS ca ON ca.id=s.absence_id
        LEFT JOIN overtime.extra_staffing_requests AS extra ON extra.id=s.extra_request_id
        LEFT JOIN overtime.users AS target
          ON target.employee_number=s.employee_number
        WHERE o.employee_number=%s AND o.status='offered'
          AND s.status='offered'
        ORDER BY s.work_date, s.shift
        """,
        (CURRENT_EMPLOYEE,),
    )
    st.subheader(f"Claim an overtime spot ({len(offers)})")
    st.caption(
        "These shifts were offered to you. Press Accept to take the shift, or "
        "Decline if you can't work it."
    )
    if offers.empty:
        st.info("No overtime is being offered to you right now.")
        return
    for _, offer in offers.iterrows():
        with st.container(border=True):
            reason_text = {
                "Vacation Week": "on vacation",
                "Vacation Day": "on a vacation day",
                "Sick Day": "out sick",
                "Personal Day": "on a personal day",
                "No Pay": "off without pay",
            }.get(str(offer["Reason"]), "off")
            offer_description = (
                f"Extra staffing · {offer['Extra reason']}  \n"
                f"Requested by: {offer['Requested by']}"
                if pd.notna(offer["Extra reason"])
                else f"job {offer['Job Symbol']}  \n"
                f"Covering for {short_name(offer['Covering for'])}, who is {reason_text}."
            )
            st.markdown(
                f"**{offer['Date']:%A, %B %d} · {offer['Shift']} shift**  \n"
                f"{display_craft(offer['Craft'])} · {offer_description}"
            )
            with st.container(horizontal=True):
                if st.button(
                    "Accept offer",
                    key=f"coverage_accept_{offer['Offer']}",
                    type="primary",
                ):
                    try:
                        respond_to_offer(
                            DATABASE_URL,
                            offer_id=int(offer["Offer"]),
                            employee_number=CURRENT_EMPLOYEE,
                            accept=True,
                        )
                        st.success("Coverage accepted.")
                        st.rerun()
                    except (ValueError, PermissionError, psycopg.Error) as error:
                        st.error(f"Could not accept this offer: {error}")
                if st.button(
                    "Decline",
                    key=f"coverage_decline_{offer['Offer']}",
                ):
                    try:
                        respond_to_offer(
                            DATABASE_URL,
                            offer_id=int(offer["Offer"]),
                            employee_number=CURRENT_EMPLOYEE,
                            accept=False,
                        )
                        st.info(
                            "Offer declined. Its scheduled hours remain in your "
                            "overtime balance."
                        )
                        st.rerun()
                    except (ValueError, PermissionError, psycopg.Error) as error:
                        st.error(f"Could not decline this offer: {error}")


def render_my_overtime_history():
    if CURRENT_EMPLOYEE is None:
        return
    with st.expander("Overtime history and balances", expanded=False):
        history = db_query(
            """
            SELECT s.work_date AS "Date", s.shift AS "Shift",
                   s.job_symbol AS "Job symbol", l.hours AS "Hours",
                   CASE WHEN s.extra_request_id IS NOT NULL THEN 'Extra staffing'
                        ELSE 'Absence coverage' END AS "Request type",
                   extra.reason AS "Extra reason", extra.requested_by AS "Requested by",
                   CASE
                     WHEN l.outcome='declined' THEN 'Declined'
                     WHEN o.status='cancelled_after_acceptance'
                       THEN 'Cancelled after acceptance'
                     WHEN o.status='no_show' THEN 'No-show'
                     ELSE 'Accepted'
                   END AS "Outcome"
            FROM overtime.coverage_overtime_ledger AS l
            JOIN overtime.coverage_offers AS o ON o.id=l.offer_id
            JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
            LEFT JOIN overtime.extra_staffing_requests AS extra ON extra.id=s.extra_request_id
            WHERE l.employee_number=%s
            ORDER BY s.work_date DESC, s.shift
            LIMIT 50
            """,
            (CURRENT_EMPLOYEE,),
        )
        balances = db_query(
            """
            SELECT u.employee_number, u.name AS "Employee", u.craft AS "Craft",
                   COALESCE(SUM(l.hours) FILTER (
                       WHERE l.created_at > COALESCE(
                           (SELECT MAX(r.created_at)
                            FROM overtime.coverage_balance_resets AS r),
                           '-infinity'::timestamptz
                       )
                   ), 0) AS "Balance hours"
            FROM overtime.users AS u
            LEFT JOIN overtime.coverage_overtime_ledger AS l
              ON l.employee_number=u.employee_number
            WHERE u.is_active
              AND u.craft IS NOT DISTINCT FROM (
                  SELECT craft FROM overtime.users WHERE employee_number=%s
              )
            GROUP BY u.employee_number, u.name, u.craft
            ORDER BY "Balance hours", u.name
            """,
            (CURRENT_EMPLOYEE,),
        )
        mine = balances[balances["employee_number"] == CURRENT_EMPLOYEE]
        st.metric(
            "My overtime balance (hours)",
            float(mine["Balance hours"].iloc[0]) if not mine.empty else 0.0,
        )
        st.subheader("My accepted and declined offers")
        if history.empty:
            st.info("No overtime offers recorded yet.")
        else:
            st.dataframe(history, width="stretch", hide_index=True)
        st.subheader("Balances for your craft")
        st.caption("Hours accepted or declined since the last balance reset.")
        st.dataframe(
            balances.drop(columns=["employee_number"]),
            width="stretch",
            hide_index=True,
        )


def render_overtime_balance_report():
    # Coverage views use the craft list that includes Foremen's all-craft access.
    CURRENT_CRAFTS = COVERAGE_CRAFTS
    with st.expander("Overtime balance and outcome report", expanded=True):
        events = db_query(
            """
            SELECT s.work_date AS "Work date", s.shift AS "Shift",
                   s.craft AS "Craft", s.job_symbol AS "Job symbol",
                   CASE WHEN s.extra_request_id IS NOT NULL THEN 'Extra staffing'
                        ELSE 'Absence coverage' END AS "Request type",
                   extra.reason AS "Extra reason", extra.requested_by AS "Requested by",
                   u.name AS "Employee", u.employee_number AS "Employee #",
                   l.hours AS "Hours", l.created_at AS "Recorded at",
                   CASE
                     WHEN o.offer_source='automatic' THEN 'Automatic fallback'
                     WHEN o.offer_source='emergency' THEN 'Emergency broadcast'
                     ELSE COALESCE(o.offered_by, 'Unknown')
                   END AS "Offered by",
                   CASE
                     WHEN l.outcome='declined' THEN 'Declined (hours counted)'
                     WHEN o.status='cancelled_after_acceptance'
                       THEN 'Cancelled after acceptance'
                     WHEN o.status='no_show' THEN 'No-show'
                     ELSE 'Accepted'
                   END AS "Outcome"
            FROM overtime.coverage_overtime_ledger AS l
            JOIN overtime.coverage_offers AS o ON o.id=l.offer_id
            JOIN overtime.coverage_slots AS s ON s.id=o.slot_id
            LEFT JOIN overtime.extra_staffing_requests AS extra ON extra.id=s.extra_request_id
            JOIN overtime.users AS u ON u.employee_number=l.employee_number
            WHERE (%s OR s.craft=ANY(%s))
            ORDER BY s.work_date DESC, u.name
            """,
            (IS_SUPERUSER, CURRENT_CRAFTS),
        )
        if events.empty:
            st.info("No accepted or declined coverage hours have been recorded.")
        else:
            st.download_button(
                "Download overtime outcomes (CSV)",
                events.to_csv(index=False),
                file_name="coverage-overtime-outcomes.csv",
                mime="text/csv",
                key="download_coverage_overtime_outcomes",
            )
            st.dataframe(
                events,
                width="stretch",
                hide_index=True,
                alt="Coverage overtime hours and outcomes, including declines and cancellations.",
            )
        balances = db_query(
            """
            SELECT u.employee_number AS "Employee #", u.name AS "Employee",
                   u.craft AS "Craft",
                   COALESCE(SUM(l.hours) FILTER (
                       WHERE l.created_at > COALESCE(
                           (SELECT MAX(r.created_at)
                            FROM overtime.coverage_balance_resets AS r),
                           '-infinity'::timestamptz
                       )
                   ), 0) AS "Balance hours",
                   COALESCE(SUM(l.hours), 0) AS "Lifetime hours"
            FROM overtime.users AS u
            LEFT JOIN overtime.coverage_overtime_ledger AS l
              ON l.employee_number=u.employee_number
            WHERE u.is_active AND (%s OR u.craft=ANY(%s))
            GROUP BY u.employee_number, u.name, u.craft
            ORDER BY "Balance hours", u.employee_number
            """,
            (IS_SUPERUSER, CURRENT_CRAFTS),
        )
        st.subheader("Current overtime balance")
        st.dataframe(
            balances,
            width="stretch",
            hide_index=True,
            alt="Accepted and declined coverage overtime hours since the last reset.",
        )
        st.download_button(
            "Download current overtime balances (CSV)",
            balances.to_csv(index=False),
            file_name="coverage-overtime-balances.csv",
            mime="text/csv",
            key="download_coverage_overtime_balances",
        )
        if IS_SUPERUSER:
            with st.form("reset_coverage_overtime_balances"):
                reset_note = st.text_input(
                    "Reset note",
                    placeholder="Optional reason for this reset",
                ).strip()
                confirm_reset = st.checkbox(
                    "Confirm reset of all coverage overtime balances"
                )
                if st.form_submit_button(
                    "Reset overtime balances",
                    disabled=not confirm_reset,
                ):
                    db_execute(
                        """
                        INSERT INTO overtime.coverage_balance_resets
                            (reset_by, note)
                        VALUES (%s, %s)
                        """,
                        (CURRENT_USERNAME, reset_note),
                    )
                    st.success(
                        "Overtime balances reset. Historical entries remain in the report."
                    )
                    st.rerun()


COVERAGE_PANEL_RENDERED = False


def render_extra_staffing_form():
    if not (IS_SUPERUSER or IS_ADMIN):
        return
    with st.expander("Bring in an Extra Employee", expanded=False):
        st.caption(
            "Request one additional employee for a special job, not to cover an "
            "absence or job symbol. Normal craft eligibility and ranked offers apply."
        )
        crafts = db_query(
            """
            SELECT craft_name FROM overtime.crafts
            WHERE (%s OR craft_name=ANY(%s))
            ORDER BY craft_name
            """,
            (IS_SUPERUSER, COVERAGE_CRAFTS),
        )["craft_name"].tolist()
        if not crafts:
            st.info("No crafts are available for your account.")
            return
        with st.form("create_extra_staffing", clear_on_submit=True):
            requested_by = st.text_input(
                "Who is requesting the extra?",
                key="extra_requested_by",
            ).strip()
            extra_reason = st.text_area(
                "What is the reason the extra is needed?",
                key="extra_reason",
                help="Describe the special work. Do not include sensitive personal information.",
            ).strip()
            extra_craft = st.selectbox(
                "Craft",
                crafts,
                index=None,
                placeholder="Select the craft needed",
                format_func=display_craft,
                key="extra_craft",
            )
            extra_date = st.date_input(
                "Day",
                value=date.today(),
                min_value=date.today(),
                format="MM-DD-YYYY",
                key="extra_work_date",
            )
            extra_shift = st.selectbox(
                "Shift",
                ["6-2PM", "2-10PM", "10-6AM"],
                index=None,
                placeholder="Select a shift",
                key="extra_shift",
            )
            submitted = st.form_submit_button("Request extra employee", type="primary")
        if submitted:
            if not requested_by or not extra_reason:
                st.error("Enter who is requesting the extra and why it is needed.")
            elif extra_craft is None or extra_shift is None:
                st.error("Select a craft and shift.")
            else:
                try:
                    create_extra_staffing_request(
                        DATABASE_URL,
                        created_by=CURRENT_USERNAME,
                        requested_by=requested_by,
                        reason=extra_reason,
                        craft=extra_craft,
                        work_date=extra_date,
                        shift=extra_shift,
                    )
                    st.session_state["coverage_flash"] = (
                        "success",
                        "Extra employee requested. Select a candidate in Jobs needing "
                        "coverage below and send an offer. Check the date filter "
                        "if you requested a later date.",
                    )
                    st.rerun()
                except (ValueError, PermissionError, psycopg.Error) as error:
                    st.error(f"Could not request an extra employee: {error}")


def render_coverage_admin_panel(show_absence_management=True):
    # The Admin Panel and the User Panel both render on every run, and the
    # panel's widget keys must stay unique, so only the first call draws it.
    global COVERAGE_PANEL_RENDERED
    if COVERAGE_PANEL_RENDERED:
        st.info(
            "Find Coverage is already open in the Admin Panel. Close that "
            "section to use it here."
        )
        return
    COVERAGE_PANEL_RENDERED = True
    CURRENT_CRAFTS = COVERAGE_CRAFTS
    if IS_SUPERUSER:
        heading_crafts = db_query(
            "SELECT craft_name FROM overtime.crafts ORDER BY craft_name"
        )["craft_name"].tolist()
    else:
        heading_crafts = sorted(CURRENT_CRAFTS)
    craft_names = ", ".join(display_craft(craft) for craft in heading_crafts)
    if len(heading_crafts) > 3:
        craft_names = "all crafts"
    st.subheader(f"Find Coverage for {craft_names}" if craft_names else "Find Coverage")
    st.caption(
        "Step 1: start coverage for a call-off. Step 2: offer each job to a "
        "person. Step 3: they answer in Available overtime."
    )
    emergency_config = db_query(
        "SELECT emergency_enabled FROM overtime.coverage_config WHERE config_id=1"
    )
    emergency_enabled = (
        bool(emergency_config.iloc[0]["emergency_enabled"])
        if not emergency_config.empty
        else False
    )
    if show_absence_management and (IS_SUPERUSER or IS_ADMIN):
        flash = st.session_state.pop("coverage_flash", None)
        if flash:
            getattr(st, flash[0])(flash[1])
        calloffs = db_query(
            """
            SELECT r.employee_number, u.name, u.craft,
                   MIN(r.request_date) AS first_day,
                   MAX(r.request_date) AS last_day,
                   MIN(r.reason) AS reason,
                   MIN(r.id) AS request_id
            FROM overtime.requests AS r
            JOIN overtime.users AS u ON u.employee_number=r.employee_number
            WHERE r.request_type='report_off'
              AND r.status<>'rejected'
              AND r.request_date >= CURRENT_DATE
              AND u.is_active
              AND (%s OR u.craft=ANY(%s))
              AND NOT EXISTS (
                  SELECT 1 FROM overtime.coverage_absences AS ca
                  WHERE ca.employee_number=r.employee_number
                    AND ca.status='active'
                    AND r.request_date BETWEEN ca.start_date AND ca.end_date
              )
            GROUP BY r.employee_number, u.name, u.craft,
                     COALESCE(r.request_group_id, r.id::text)
            ORDER BY MIN(r.request_date), u.name
            """,
            (IS_SUPERUSER, CURRENT_CRAFTS),
        )
        if not calloffs.empty:
            st.subheader(f"Call-offs waiting for you ({len(calloffs)})")
            st.caption(
                "Employees who reported off. Press Start coverage to open the "
                "job for overtime, then choose who to offer it to below."
            )
            for _, calloff in calloffs.iterrows():
                with st.container(border=True):
                    day_text = f"{calloff['first_day']:%a %m-%d-%Y}"
                    if calloff["last_day"] != calloff["first_day"]:
                        day_text += f" through {calloff['last_day']:%a %m-%d-%Y}"
                    st.markdown(
                        f"**{calloff['name']}** · {display_craft(calloff['craft'])} · "
                        f"{day_text}"
                    )
                    st.caption(f"Reason: {calloff['reason'] or '—'}")
                    if st.button(
                        "Start coverage",
                        type="primary",
                        key=f"start_calloff_{calloff['request_id']}",
                    ):
                        try:
                            new_absence = create_gf_absence(
                                DATABASE_URL,
                                employee_number=calloff["employee_number"],
                                created_by=CURRENT_USERNAME,
                                start_date=calloff["first_day"],
                                end_date=calloff["last_day"],
                                reason=str(calloff["reason"] or "Reported off"),
                                admin_note="",
                            )
                            created = db_query(
                                "SELECT COUNT(*) AS n FROM overtime.coverage_slots "
                                "WHERE absence_id=%s",
                                (new_absence,),
                            ).iloc[0]["n"]
                            if created:
                                st.session_state["coverage_flash"] = (
                                    "success",
                                    f"{created} job(s) now need coverage. See "
                                    "\"Open jobs - send overtime offers\" below.",
                                )
                            else:
                                st.session_state["coverage_flash"] = (
                                    "warning",
                                    f"{calloff['name']} is not scheduled to work "
                                    "on those days, so no coverage is needed.",
                                )
                            st.rerun()
                        except (ValueError, PermissionError, psycopg.Error) as error:
                            st.error(f"Could not start coverage: {error}")

    if show_absence_management and (IS_SUPERUSER or IS_ADMIN):
        employees = db_query(
            """
            SELECT employee_number, name, craft, job_symbol
            FROM overtime.users
            WHERE is_active AND (%s OR craft=ANY(%s))
            ORDER BY name
            """,
            (IS_SUPERUSER, CURRENT_CRAFTS),
        )
        if employees.empty:
            st.info("Add active employees before creating coverage needs.")
        else:
            employee_labels = {
                row["employee_number"]: (
                    f"{row['name']} · #{row['employee_number']} · "
                    f"{row['job_symbol'] or 'no symbol'} · "
                    f"{display_craft(row['craft'])}"
                )
                for _, row in employees.iterrows()
            }
            with st.expander("Make a request to cover a job", expanded=False):
                st.caption(
                    "Use this when an employee called off by phone. Step 1: find "
                    "the employee. Step 2: say why they are off and "
                    "for which day(s). Step 3: send the request, then offer the "
                    "overtime below."
                )
                with st.form("create_gf_coverage_absence", clear_on_submit=True):
                    employee_number = st.selectbox(
                        "Employee (type a name, employee number or job symbol)",
                        employees["employee_number"].tolist(),
                        format_func=lambda value: employee_labels[value],
                        index=None,
                        placeholder="Search",
                    )
                    reason = st.selectbox(
                        "Why is the employee off?",
                        [
                            "Vacation",
                            "Sick",
                            "Personal day",
                            "Bereavement",
                            "Jury duty",
                            "Training",
                            "Other",
                        ],
                    )
                    absence_dates = st.date_input(
                        "Day or range of days off",
                        value=(date.today(), date.today()),
                        format="MM-DD-YYYY",
                        help="Pick one day twice, or a start and end date. "
                        "Coverage needs are created for each scheduled workday.",
                    )
                    admin_note = st.text_input(
                        "Short note (optional)",
                        help="Do not include sensitive details.",
                    )
                    submitted = st.form_submit_button(
                        "Send Coverage Request",
                        type="primary",
                    )
                if submitted:
                    if employee_number is None:
                        st.error("Choose an employee.")
                    elif (
                        not isinstance(absence_dates, tuple)
                        or len(absence_dates) != 2
                        or absence_dates[0] is None
                        or absence_dates[1] is None
                    ):
                        st.error("Select a start and end date.")
                    else:
                        try:
                            new_absence = create_gf_absence(
                                DATABASE_URL,
                                employee_number=employee_number,
                                created_by=CURRENT_USERNAME,
                                start_date=absence_dates[0],
                                end_date=absence_dates[1],
                                reason=reason,
                                admin_note=admin_note,
                            )
                            created = db_query(
                                "SELECT COUNT(*) AS n FROM overtime.coverage_slots "
                                "WHERE absence_id=%s",
                                (new_absence,),
                            ).iloc[0]["n"]
                            st.session_state["coverage_flash"] = (
                                ("success", f"{created} job(s) now need coverage.")
                                if created
                                else (
                                    "warning",
                                    "That employee is not scheduled to work on "
                                    "those days, so no coverage is needed.",
                                )
                            )
                            st.rerun()
                        except (
                            ValueError,
                            PermissionError,
                            psycopg.Error,
                        ) as error:
                            st.error(f"Could not create the coverage need: {error}")

    if show_absence_management and (IS_SUPERUSER or IS_ADMIN):
        render_extra_staffing_form()

    if show_absence_management and (IS_SUPERUSER or IS_ADMIN):
        absences = db_query(
            """
            SELECT ca.id, ca.start_date, ca.end_date, employee.name,
                   employee.craft, ca.reason, ca.admin_note
            FROM overtime.coverage_absences AS ca
            JOIN overtime.users AS employee
              ON employee.employee_number=ca.employee_number
            WHERE ca.status='active' AND (%s OR employee.craft=ANY(%s))
            ORDER BY ca.start_date, employee.name
            """,
            (IS_SUPERUSER, CURRENT_CRAFTS),
        )
        if not absences.empty:
            with st.expander("Cancel an OT request", expanded=False):
                st.caption(
                    "To change an absence, cancel it and create a replacement. "
                    "Accepted coverage hours and the original history are retained."
                )
                for _, absence in absences.iterrows():
                    st.write(
                        f"**{absence['name']} · {display_craft(absence['craft'])}** · "
                        f"{absence['start_date']:%m-%d-%Y} through "
                        f"{absence['end_date']:%m-%d-%Y}"
                    )
                    st.caption(f"Reason: {absence['reason']}")
                    if st.button(
                        "Cancel absence and coverage",
                        key=f"cancel_coverage_absence_{absence['id']}",
                    ):
                        try:
                            cancel_gf_absence(
                                DATABASE_URL,
                                absence_id=int(absence["id"]),
                                changed_by=CURRENT_USERNAME,
                            )
                            st.success("Absence and its coverage needs were cancelled.")
                            st.rerun()
                        except (
                            ValueError,
                            PermissionError,
                            psycopg.Error,
                        ) as error:
                            st.error(f"Could not cancel this absence: {error}")

    coverage_expander = st.expander(
        "Send overtime offers - action required",
        expanded=True,
        key="coverage_management_expander",
        on_change="rerun",
    )
    if not coverage_expander.open:
        return
    coverage_expander.caption(
        "1. Choose a start and end date. These dates apply to all sections below "
        "and the CSV report. 2. Open a section to review jobs or send offers."
    )
    date_range = coverage_expander.date_input(
        "Show coverage jobs from / to",
        value=(date.today(), date.today() + timedelta(days=7)),
        format="MM-DD-YYYY",
        key="coverage_report_date_range",
    )
    if (
        not isinstance(date_range, tuple)
        or len(date_range) != 2
        or date_range[0] is None
        or date_range[1] is None
        or date_range[0] > date_range[1]
    ):
        coverage_expander.info("Select a valid start and end date to view coverage jobs.")
        return
    slots = db_query(
        """
        SELECT s.id AS "Slot", s.work_date AS "Date", s.shift AS "Shift",
               s.craft AS "Craft", s.job_symbol AS "Job Symbol",
               s.employee_number AS "Employee #",
               COALESCE(employee.name, 'Extra employee') AS "Employee",
               s.status AS "Status", COALESCE(ca.admin_note, '') AS "Admin note",
               CASE WHEN %s THEN COALESCE(extra.reason, ca.reason) ELSE NULL END AS "Full reason",
               ca.reason AS "Absence reason", extra.reason AS "Extra reason",
               extra.requested_by AS "Requested by",
               CASE WHEN s.extra_request_id IS NOT NULL THEN 'Extra staffing'
                    ELSE 'Absence coverage' END AS "Request type",
               s.assigned_offer_id AS "Offer",
               cover.name AS "Assigned cover"
        FROM overtime.coverage_slots AS s
        LEFT JOIN overtime.coverage_absences AS ca ON ca.id=s.absence_id
        LEFT JOIN overtime.extra_staffing_requests AS extra ON extra.id=s.extra_request_id
        LEFT JOIN overtime.users AS employee
          ON employee.employee_number=s.employee_number
        LEFT JOIN overtime.coverage_offers AS assigned
          ON assigned.id=s.assigned_offer_id
        LEFT JOIN overtime.users AS cover
          ON cover.employee_number=assigned.employee_number
        WHERE (ca.status='active' OR s.extra_request_id IS NOT NULL)
          AND s.work_date BETWEEN %s AND %s
          AND (%s OR s.craft=ANY(%s))
        ORDER BY s.work_date, s.shift, s.craft, s.job_symbol
        """,
        (
            IS_SUPERUSER,
            date_range[0],
            date_range[1],
            IS_SUPERUSER,
            CURRENT_CRAFTS,
        ),
    )
    if slots.empty:
        coverage_expander.info("No active coverage jobs for the selected dates.")
        return

    safe_report = slots[
        [
            "Date",
            "Shift",
            "Craft",
            "Job Symbol",
            "Status",
            "Employee",
            "Assigned cover",
            "Request type",
            "Requested by",
            "Extra reason",
        ]
    ].copy()
    coverage_expander.caption(
        f"Showing jobs from {date_range[0]:%m-%d-%Y} through {date_range[1]:%m-%d-%Y}."
    )
    coverage_expander.download_button(
        "Download coverage report (CSV)",
        safe_report.to_csv(index=False),
        file_name="coverage-report.csv",
        mime="text/csv",
        key="download_coverage_report",
    )
    status_counts = slots["Status"].value_counts()
    needs_count = int(status_counts.get("blanked", 0))
    waiting_count = int(status_counts.get("offered", 0))
    covered_count = int(status_counts.get("covered", 0))
    coverage_expander.warning(
        f"{needs_count} {'opening has' if needs_count == 1 else 'openings have'} no pending offer."
        if needs_count else "No openings need a new offer for the selected dates."
    )
    coverage_expander.caption(
        "Creating an opening does not send an offer. "
        "Select an employee and send an offer below."
    )
    jobs_expander = coverage_expander.expander(
        "Open jobs - send overtime offers",
        expanded=True,
        key="coverage_jobs_expander",
        on_change="rerun",
    )
    if jobs_expander.open:
        needs_by_craft = (
            slots.loc[slots["Status"] == "blanked", "Craft"]
            .map(display_craft)
            .value_counts()
            .sort_index()
        )
        needs_summary = " · ".join(
            f"{craft}: {count} needed" for craft, count in needs_by_craft.items()
        ) or "0 jobs need coverage"
        jobs_expander.caption(
            f"{needs_summary} · {waiting_count} waiting for an answer · "
            f"{covered_count} filled"
        )
        jobs_expander.caption(
            "Counts apply to the dates selected above. "
            "Select an eligible employee below, then select Send overtime offer. "
            "The job is filled only when they accept."
        )
        needs_container = jobs_expander.container()
        if not needs_count:
            needs_container.info("No jobs need coverage for the selected days.")
    waiting_expander = coverage_expander.expander(
        "Awaiting responses",
        expanded=False,
        key="coverage_awaiting_responses",
        on_change="rerun",
    )
    if waiting_expander.open:
        waiting_expander.caption(
            f"{waiting_count} jobs awaiting a response. These jobs are not filled "
            "until an employee accepts. Employees respond in User Panel > Available overtime."
        )
        if not waiting_count:
            waiting_expander.info("No offers are awaiting responses for the selected days.")
    filled_expander = coverage_expander.expander(
        "Filled jobs",
        expanded=False,
        key="coverage_filled_jobs",
        on_change="rerun",
    )
    if filled_expander.open:
        filled_expander.caption(f"{covered_count} filled jobs")
        if not covered_count:
            filled_expander.info("No filled jobs for the selected days.")
    previous_date = None
    day_expander = None
    for _, slot in slots.iterrows():
        if slot["Status"] == "blanked":
            if not jobs_expander.open:
                continue
            if slot["Date"] != previous_date:
                previous_date = slot["Date"]
                day_expander = needs_container.expander(
                    previous_date.strftime("%A %m-%d-%Y"),
                    expanded=True,
                    key=f"coverage_needs_day_{previous_date.isoformat()}",
                    on_change="rerun",
                )
            if day_expander is None or not day_expander.open:
                continue
            slot_container = day_expander
        elif slot["Status"] == "offered" and waiting_expander.open:
            slot_container = waiting_expander
        elif slot["Status"] == "covered" and filled_expander.open:
            slot_container = filled_expander
        else:
            continue
        with slot_container.container(border=True):
            craft_label = display_craft(slot["Craft"])
            is_extra = pd.notna(slot.get("Extra reason"))
            who_off = short_name(slot["Employee"])
            off_phrase = {
                "Vacation Week": "is on a vacation week",
                "Vacation Day": "is on a vacation day",
                "Sick Day": "is out sick",
                "Personal Day": "is on a personal day",
                "No Pay": "is off without pay",
            }.get(str(slot["Absence reason"]), "is off")
            why = f"{who_off} {off_phrase}."
            when = f"{slot['Date']:%A, %b %d} for the {slot['Shift']} shift"
            if is_extra:
                status_label = {
                    "blanked": "needs an employee",
                    "offered": "awaiting a response",
                    "covered": "filled",
                }.get(slot["Status"], slot["Status"])
                st.markdown(
                    f"**Extra {craft_label} employee, {when} · {status_label}**"
                )
                st.write(f"Requested by: {slot['Requested by']}")
                st.write(f"Reason: {slot['Extra reason']}")
                if slot["Status"] == "covered":
                    st.write(f"Assigned employee: {slot['Assigned cover']}")
            elif slot["Status"] == "covered":
                cover_name = str(slot.get("Assigned cover") or "").strip()
                if cover_name in ("", "nan", "None"):
                    cover_name = "Someone"
                st.markdown(
                    f"🟢 **{craft_label} job, {when}**  \n"
                    f"{cover_name} is covering for {who_off}."
                )
            elif slot["Status"] == "offered":
                st.markdown(
                    f"🟡 **{craft_label} coverage is still needed on {when}.**  \n"
                    f"{why} Waiting for an answer."
                )
            else:
                st.markdown(
                    f"🔴 **{craft_label} coverage is needed on {when}.**  \n"
                    f"{why}"
                )
            if not is_extra:
                st.caption(f"Job {slot['Job Symbol']} · Employee #{slot['Employee #']}")
            if IS_SUPERUSER:
                st.caption(f"Full reason: {slot['Full reason']}")
                st.caption(f"Admin note: {slot['Admin note'] or '—'}")
            elif slot["Admin note"]:
                st.caption(f"Admin note: {slot['Admin note']}")
            if slot["Status"] in ("blanked", "offered") and (
                IS_SUPERUSER or IS_ADMIN
            ):
                if IS_ADMIN and slot["Craft"] not in CURRENT_CRAFTS:
                    continue
                try:
                    candidates = eligible_candidates(
                        DATABASE_URL, int(slot["Slot"])
                    )
                except (ValueError, psycopg.Error) as error:
                    st.error(f"Could not load eligible candidates: {error}")
                    continue
                if candidates:
                    candidate_options = [
                        person["employee_number"] for person in candidates
                    ]
                    candidate_labels = {
                        person["employee_number"]: (
                            f"{person['name']} · #{person['employee_number']} · "
                            f"{person['hours']} OT hours"
                            + (
                                " · GF approval required"
                                if person["gf_approval_state"] == "approval_required"
                                else ""
                            )
                        )
                        for person in candidates
                    }
                    candidate = st.selectbox(
                        "Who to offer this job to (fewest overtime hours first)",
                        candidate_options,
                        format_func=lambda value: candidate_labels[value],
                        key=f"coverage_candidate_{slot['Slot']}",
                    )
                    selected_candidate = next(
                        person
                        for person in candidates
                        if person["employee_number"] == candidate
                    )
                    if (
                        selected_candidate["gf_approval_state"]
                        == "approval_required"
                    ):
                        st.warning(
                            "This candidate has worked six consecutive days. "
                            "A General Foreman must approve the one-time exception."
                        )
                        if IS_SUPERUSER and st.button(
                            "Approve one-time six-day exception",
                            key=f"coverage_approve_six_days_{slot['Slot']}",
                        ):
                            try:
                                approve_over_six_day_exception(
                                    DATABASE_URL,
                                    slot_id=int(slot["Slot"]),
                                    employee_number=candidate,
                                    approved_by=CURRENT_USERNAME,
                                )
                                st.success("One-time six-day exception approved.")
                                st.rerun()
                            except (
                                ValueError,
                                PermissionError,
                                psycopg.Error,
                            ) as error:
                                st.error(f"Could not approve this exception: {error}")
                    elif st.button(
                        "Send overtime offer",
                        key=f"coverage_offer_{slot['Slot']}",
                        type="primary",
                    ):
                        try:
                            offer_coverage_slot(
                                DATABASE_URL,
                                slot_id=int(slot["Slot"]),
                                employee_number=candidate,
                                offered_by=CURRENT_USERNAME,
                            )
                            st.success("Coverage offer sent in the app.")
                            st.rerun()
                        except (ValueError, PermissionError, psycopg.Error) as error:
                            st.error(f"Could not send this offer: {error}")
                    if emergency_enabled:
                        confirm_broadcast = st.checkbox(
                            "I understand this notifies every eligible candidate",
                            key=f"confirm_emergency_{slot['Slot']}",
                        )
                        if st.button(
                            "Emergency broadcast to all eligible candidates",
                            key=f"coverage_broadcast_{slot['Slot']}",
                            disabled=not confirm_broadcast,
                        ):
                            try:
                                offered_count = broadcast_coverage_slot(
                                    DATABASE_URL,
                                    slot_id=int(slot["Slot"]),
                                    broadcast_by=CURRENT_USERNAME,
                                )
                                if offered_count:
                                    st.success(
                                        f"Emergency offer sent in the app to "
                                        f"{offered_count} eligible candidate(s)."
                                    )
                                else:
                                    st.info("All eligible candidates already have offers.")
                                st.rerun()
                            except (ValueError, PermissionError, psycopg.Error) as error:
                                st.error(f"Could not broadcast emergency offers: {error}")
                else:
                    st.info(
                        "No eligible employees. No additional employees currently meet "
                        "all requirements for this job: an active same-craft account, "
                        "availability for this shift, no absence or schedule/offer "
                        "conflict, and applicable rest and consecutive-day limits. "
                        "Check employee availability and work schedules; employees "
                        "already offered this job are not listed again."
                    )
            if slot["Status"] == "covered" and slot["Offer"] is not None:
                with st.container(horizontal=True):
                    if st.button(
                        "Reopen coverage",
                        key=f"coverage_reopen_{slot['Slot']}",
                    ):
                        try:
                            end_coverage_offer(
                                DATABASE_URL,
                                offer_id=int(slot["Offer"]),
                                changed_by=CURRENT_USERNAME,
                                outcome="cancelled_after_acceptance",
                            )
                            st.success(
                                "Coverage reopened. Accepted hours remain in the balance."
                            )
                            st.rerun()
                        except (
                            ValueError,
                            PermissionError,
                            psycopg.Error,
                        ) as error:
                            st.error(f"Could not reopen coverage: {error}")
                    if st.button(
                        "Mark no-show",
                        key=f"coverage_no_show_{slot['Slot']}",
                    ):
                        try:
                            end_coverage_offer(
                                DATABASE_URL,
                                offer_id=int(slot["Offer"]),
                                changed_by=CURRENT_USERNAME,
                                outcome="no_show",
                            )
                            st.warning(
                                "No-show recorded. Accepted hours remain in the balance."
                            )
                            st.rerun()
                        except (
                            ValueError,
                            PermissionError,
                            psycopg.Error,
                        ) as error:
                            st.error(f"Could not record the no-show: {error}")


def render_off_calendar():
    today = date.today()
    month_choices = []
    year, month = today.year, today.month - 1 or 12
    if today.month == 1:
        year -= 1
    for _ in range(14):
        month_choices.append((year, month))
        month += 1
        if month == 13:
            month, year = 1, year + 1
    selected_month = st.selectbox(
        "Month",
        month_choices,
        index=1,
        format_func=lambda ym: f"{calendar.month_name[ym[1]]} {ym[0]}",
        key="off_calendar_month",
    )
    if IS_SUPERUSER:
        craft_options = db_query(
            "SELECT craft_name FROM overtime.crafts ORDER BY craft_name"
        )["craft_name"].tolist()
    else:
        craft_options = sorted(COVERAGE_CRAFTS)
    if "off_calendar_craft_buttons" not in st.session_state:
        st.session_state["off_calendar_craft_buttons"] = craft_options
    if st.button("All crafts", key="off_calendar_all_crafts"):
        st.session_state["off_calendar_craft_buttons"] = craft_options
    selected_crafts = st.pills(
        "Crafts",
        craft_options,
        selection_mode="multi",
        format_func=display_craft,
        key="off_calendar_craft_buttons",
        width="stretch",
    )
    if not selected_crafts:
        st.info("Choose at least one craft.")
        return
    first_day = date(selected_month[0], selected_month[1], 1)
    last_day = date(
        selected_month[0],
        selected_month[1],
        calendar.monthrange(selected_month[0], selected_month[1])[1],
    )
    off_rows = db_query(
        """
        SELECT DISTINCT u.name, COALESCE(r.craft, u.craft) AS craft,
               r.request_date, r.reason,
               COALESCE(s.shift, r.shift, u.shift) AS shift,
               s.status AS slot_status, cover.name AS cover_name
        FROM overtime.requests AS r
        JOIN overtime.users AS u ON u.employee_number=r.employee_number
        LEFT JOIN overtime.coverage_slots AS s
          ON s.employee_number=r.employee_number
         AND s.work_date=r.request_date
         AND s.status IN ('blanked', 'offered', 'covered')
         AND EXISTS (
             SELECT 1 FROM overtime.coverage_absences AS ca
             WHERE ca.id=s.absence_id AND ca.status='active'
         )
        LEFT JOIN overtime.coverage_offers AS o ON o.id=s.assigned_offer_id
        LEFT JOIN overtime.users AS cover
          ON cover.employee_number=o.employee_number
        WHERE r.request_type='report_off'
          AND r.status<>'rejected'
          AND r.request_date BETWEEN %s AND %s
          AND COALESCE(r.craft, u.craft)=ANY(%s)
        ORDER BY r.request_date, u.name
        """,
        (first_day, last_day, selected_crafts),
    )
    rows = [
        (
            row["name"],
            display_craft(row["craft"]),
            row["request_date"],
            row["reason"],
            row["shift"] if pd.notna(row["shift"]) else None,
            row["slot_status"] if pd.notna(row["slot_status"]) else None,
            row["cover_name"] if pd.notna(row["cover_name"]) else None,
        )
        for _, row in off_rows.iterrows()
    ]
    st.caption(
        f"{len(rows)} absence day(s) this month. Select a date to see its full "
        "details below the calendar. Select several crafts to compare them."
    )
    suffix = (
        ""
        if len(selected_crafts) == len(craft_options)
        else " (" + ", ".join(display_craft(c) for c in selected_crafts) + ")"
    )
    st.download_button(
        "Save calendar PDF",
        data=build_calendar_pdf(selected_month[0], selected_month[1], rows, suffix),
        file_name=f"who-is-off-{selected_month[0]}-{selected_month[1]:02d}.pdf",
        mime="application/octet-stream",
        key="download_off_calendar_pdf",
        on_click="ignore",
        help="Save a PDF file to your device without leaving the calendar.",
    )
    st.caption(
        "Save the PDF, then attach it to a message in your normal email app. "
        "To print, open the saved file and choose Print. If your browser opens "
        "a PDF preview instead, use its Download/Save or Share control; use Back "
        "to return to the portal, or close the preview tab if it opened separately."
    )
    selected_day = st.session_state.get("off_calendar_selected_day")
    if not isinstance(selected_day, date) or not first_day <= selected_day <= last_day:
        selected_day = today if first_day <= today <= last_day else first_day
        st.session_state["off_calendar_selected_day"] = selected_day
    st.subheader(f"{calendar.month_name[selected_month[1]]} {selected_month[0]}")
    st.html("""
    <style>
    .st-key-off_calendar_scroll { overflow-x: auto; }
    .st-key-off_calendar_grid { min-width: 1050px; }
    </style>
    """)
    calendar_scroll = st.container(key="off_calendar_scroll")
    calendar_grid = calendar_scroll.container(key="off_calendar_grid")
    weekday_columns = calendar_grid.columns(7, wrap=False)
    for column, weekday in zip(
        weekday_columns,
        ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"),
    ):
        column.markdown(f"**{weekday}**")
    by_day = entries_by_day(rows)
    for week in month_weeks(*selected_month):
        day_columns = calendar_grid.columns(7, wrap=False)
        for column, weekday, day in zip(day_columns, WEEKDAYS, week):
            if not day:
                continue
            work_date = date(selected_month[0], selected_month[1], day)
            with column.container(border=True):
                st.button(
                    f"{weekday} {day}",
                    key=f"off_calendar_day_{work_date.isoformat()}",
                    type="primary" if work_date == selected_day else "secondary",
                    width="stretch",
                    on_click=st.session_state.update,
                    args=({"off_calendar_selected_day": work_date},),
                )
                people = by_day.get(day, [])
                if not people:
                    st.caption("No absences")
                for name, craft, reason, shift, cover_text, _ in people:
                    st.write(name)
                    st.caption(f"{craft} · {shift} · {reason}")
                    if cover_text:
                        st.caption(cover_text)
    st.subheader(selected_day.strftime("%A, %B %d, %Y"))
    daily_rows = [row for row in rows if row[2] == selected_day]
    if not daily_rows:
        st.info("No absences for the selected date and crafts.")
    for name, craft, _, reason, shift, status, cover in daily_rows:
        with st.container(border=True):
            st.write(f"**{name}**")
            st.write(f"{craft} · {shift or 'No shift recorded'}")
            st.write(f"Reason: {reason or 'Off'}")
            if cover:
                st.success(f"Covered by {cover}")
            elif status == "offered":
                st.warning("Awaiting a response to a coverage offer.")
            elif status == "covered":
                st.info("Covered; covering employee not recorded.")
            elif status:
                st.warning("Needs coverage; no offer is awaiting a response.")
            else:
                st.info("No active coverage job recorded.")


def render_coverage_settings():
    settings = db_query(
        """
        SELECT shared_email, emergency_enabled,
               automatic_fallback_enabled, admin_timeout_minutes,
               report_timezone
        FROM overtime.coverage_config
        WHERE config_id=1
        """
    ).iloc[0]
    st.subheader("Coverage notification settings")
    st.info(
        "Coverage notifications appear in-app and are also emailed when SMTP is "
        "configured (employees who chose Text only are not emailed). "
        "Text messaging is not yet set up. "
        "Automatic fallback uses a separate worker and offers one ranked eligible "
        "candidate at a time after the configured timeout."
    )
    with st.form("coverage_settings_form"):
        shared_email = st.text_input(
            "Shared coverage inbox",
            value=settings["shared_email"] or "",
            help="Must be a @jgivtek.com address. It is also used as the reply-to on emails sent to employees.",
        ).strip()
        report_timezone = st.text_input(
            "Report time zone",
            value=settings["report_timezone"] or "",
            placeholder="For example: America/New_York",
        ).strip()
        emergency_enabled = st.checkbox(
            "Allow manual emergency offers",
            value=bool(settings["emergency_enabled"]),
            help="The time-sensitive emergency window is not configured.",
        )
        automatic_fallback_enabled = st.checkbox(
            "Enable automatic fallback",
            value=bool(settings["automatic_fallback_enabled"]),
            help="After the timeout, the worker offers the highest-ranked eligible candidate. A decline immediately moves to the next eligible candidate.",
        )
        timeout_minutes = st.number_input(
            "Admin response timeout (minutes)",
            min_value=1,
            max_value=10080,
            value=int(settings["admin_timeout_minutes"] or 60),
        )
        if automatic_fallback_enabled and not report_timezone:
            st.warning(
                "Set a report time zone to allow same-day automatic offers. "
                "Without one, the worker skips coverage dates that are today or earlier."
            )
        if st.form_submit_button("Save coverage settings"):
            if shared_email and not re.fullmatch(
                r"[^@\s]+@jgivtek\.com", shared_email, re.IGNORECASE
            ):
                st.error("Use a site address ending in @jgivtek.com.")
            elif report_timezone and _timezone_is_invalid(report_timezone):
                st.error("Enter a valid IANA report time zone.")
            else:
                db_execute(
                    """
                    UPDATE overtime.coverage_config
                    SET shared_email=%s, report_timezone=%s,
                        emergency_enabled=%s,
                        automatic_fallback_enabled=%s,
                        admin_timeout_minutes=%s,
                        automatic_fallback_enabled_at=CASE
                            WHEN %s AND NOT automatic_fallback_enabled
                                THEN CURRENT_TIMESTAMP
                            WHEN NOT %s THEN NULL
                            ELSE automatic_fallback_enabled_at
                        END,
                        updated_by=%s, updated_at=CURRENT_TIMESTAMP
                    WHERE config_id=1
                    """,
                    (
                        shared_email,
                        report_timezone,
                        emergency_enabled,
                        automatic_fallback_enabled,
                        int(timeout_minutes),
                        automatic_fallback_enabled,
                        automatic_fallback_enabled,
                        CURRENT_USERNAME,
                    ),
                )
                st.success("Coverage settings saved.")
                st.rerun()


if CURRENT_ROLE in ("superuser", "admin"):
    with pages["Admin Panel"]:
        admin_panel_groups = {
            "Operations": (
                ["Employee availability & report-offs", "Find Coverage", "Who Is Off", "Overtime Report"]
                if IS_SUPERUSER
                else ["Find Coverage", "Who Is Off", "Overtime Report"]
            ),
        }
        if IS_SUPERUSER:
            admin_panel_groups["People & Access"] = [
                "Create Admin",
                "Set User Permissions",
            ]
        if IS_SUPERUSER:
            admin_panel_groups["System"] = [
                "Coverage configuration",
                "Rules reference",
            ]
        selected_admin_group = st.segmented_control(
            "Area",
            list(admin_panel_groups),
            default="Operations",
            key="admin_panel_group",
            width="stretch",
            help="Groups are limited to the functions your role allows.",
        )
        group_sections = admin_panel_groups.get(selected_admin_group, [])
        if len(group_sections) > 1:
            selected_admin_section = st.segmented_control(
                "Task",
                group_sections,
                default=group_sections[0],
                key=f"admin_panel_section_{selected_admin_group}",
                width="stretch",
                wrap=True,
            )
        else:
            selected_admin_section = group_sections[0] if group_sections else None
        if selected_admin_section not in group_sections:
            selected_admin_section = None
        section_descriptions = {
            "Employee availability & report-offs": (
                "Record reported absences and send their jobs to Find Coverage, "
                "or mark saved overtime availability as reviewed. Dismiss only duplicates or errors."
            ),
            "Find Coverage": (
                "Fill the jobs left empty when someone is out. Enter who is off "
                "and why, then offer the overtime to a qualified employee, send "
                "an emergency broadcast, or mark a no-show."
            ),
            "Who Is Off": (
                "A month calendar showing who is off each day, including "
                "vacation weeks. View it here or print it."
            ),
            "Overtime Report": (
                "Overtime hours, accepted and declined offers, and current "
                "balances. Download them as CSV."
            ),
            "Create Admin": "Choose which crafts each Admin coordinates.",
            "Set User Permissions": (
                "Choose who is a Supervisor, an Admin, or a User."
            ),
            "Coverage configuration": (
                "App-wide coverage settings: shared email, time zone, "
                "emergency broadcast and automatic fallback."
            ),
            "Rules reference": "The written rules for the site. View, print or download.",
        }
        if selected_admin_section in section_descriptions:
            supervisor_only_tasks = {
                "Create Admin",
                "Coverage configuration",
                "Rules reference",
            }
            if not IS_SUPERUSER:
                access_note = "Admin function (your assigned crafts only)"
            elif selected_admin_section in supervisor_only_tasks:
                access_note = "Supervisor function"
            else:
                access_note = "Shared Admin and Supervisor function"
            st.caption(
                f"**{access_note}.** {section_descriptions[selected_admin_section]}"
            )
        if selected_admin_section == "Set User Permissions":
            render_user_permissions()
        elif selected_admin_section == "Create Admin":
            render_craft_coordinator_management()
        elif IS_SUPERUSER and selected_admin_section == "Rules reference":
            st.subheader("Rules and user directions")
            st.caption(
                "Three guides to the current app. Rules explains what happens; "
                "User Directions gives step-by-step instructions; "
                "Buttons & Workflows by Role explains each role's controls."
            )
            selected_document = st.segmented_control(
                "Document",
                ["Overtime Portal Rules", "User Directions", "Buttons & Workflows by Role"],
                default="Overtime Portal Rules",
                key="rules_reference_document",
                wrap=True,
            )
            if selected_document == "Buttons & Workflows by Role":
                st.download_button(
                    "Download Buttons & Workflows by Role (PDF)",
                    data=build_button_workflows_pdf(),
                    file_name="overtime-buttons-workflows-by-role.pdf",
                    mime="application/pdf",
                    key="download_button_workflows_pdf",
                    on_click="ignore",
                )
                st.iframe(
                    build_button_workflows_html(), height=700,
                    alt="Buttons and intended workflows, organized by User, Admin, then Supervisor.",
                )
            elif selected_document == "User Directions":
                st.download_button(
                    "Download User Directions (PDF)",
                    data=build_user_directions_pdf(),
                    file_name="overtime-user-directions.pdf",
                    mime="application/pdf",
                    key="download_user_directions_pdf",
                    on_click="ignore",
                )
                st.iframe(
                    build_user_directions_html(), height=700,
                    alt="User Directions: step-by-step instructions for employees, Admins, and Supervisors.",
                )
            else:
                st.download_button(
                    "Download Overtime Portal Rules (PDF)",
                    data=build_rules_pdf(),
                    file_name="overtime-rules-reference.pdf",
                    mime="application/pdf",
                    key="download_rules_reference_pdf",
                    on_click="ignore",
                )
                st.iframe(
                    build_rules_html(), height=700,
                    alt="Overtime Portal Rules: current app roles, coverage rules, and work limits.",
                )
            st.caption(
                "Use Print inside the document to print, or download its PDF. "
                "You can share the saved PDFs with employees."
            )
        elif selected_admin_section == "Find Coverage":
            render_coverage_admin_panel()
        elif selected_admin_section == "Who Is Off":
            render_off_calendar()
        elif selected_admin_section == "Overtime Report":
            render_overtime_balance_report()
        elif IS_SUPERUSER and selected_admin_section == "Coverage configuration":
            render_coverage_settings()

if IS_SUPERUSER or IS_ADMIN:
    def render_manage_employees():
        active_df = db_query(
            """
            SELECT u.employee_number AS "Employee Number", u.name AS "Name",
                   u.phone AS "Phone Number", u.email AS "Email Address",
                   u.craft AS "Craft", u.shift AS "Base Shift",
                   u.job_symbol AS "Job Symbol", u.notes AS "Notes",
                   COALESCE(s.overrides, '{}'::jsonb) AS shift_overrides
            FROM overtime.users AS u
            LEFT JOIN LATERAL (
                SELECT jsonb_object_agg(weekday, shift) AS overrides
                FROM overtime.employee_shift_overrides
                WHERE employee_number=u.employee_number
            ) AS s ON TRUE
            WHERE u.is_active
            ORDER BY u.name
            """
        )
        active_df["Shift"] = active_df.apply(
            lambda row: employee_shift_schedule_label(
                row["Job Symbol"],
                row["Base Shift"],
                row["shift_overrides"],
            ),
            axis=1,
        )
        active_df = active_df.drop(columns=["Base Shift", "shift_overrides"])
        if IS_SUPERUSER:
            with st.expander("Employee Database", expanded=False):
                employee_sort_columns = {
                    "Name": "Name",
                    "Employee Number": "Employee Number",
                    "Job Symbol": "Job Symbol",
                }
                sort_label = st.selectbox(
                    "Sort employees by",
                    list(employee_sort_columns),
                    key="employee_database_sort",
                )
                sort_column = employee_sort_columns[sort_label]
                tie_breakers = [
                    column
                    for column in ("Name", "Employee Number", "Job Symbol")
                    if column != sort_column
                ]
                sorted_employees = active_df.sort_values(
                    by=[sort_column, *tie_breakers],
                    key=lambda values: values.fillna("").astype(str).str.casefold(),
                    kind="stable",
                )
                employee_numbers = sorted_employees["Employee Number"].tolist()
                if employee_numbers:
                    selected_employee_number = st.selectbox(
                        "Select employee to view",
                        employee_numbers,
                        format_func=lambda employee_number: (
                            f"{active_df.loc[active_df['Employee Number'] == employee_number, 'Name'].iloc[0]} "
                            f"(#{employee_number})"
                        ),
                        key="employee_database_selection",
                    )
                    employee_data = active_df.loc[
                        active_df["Employee Number"] == selected_employee_number
                    ].iloc[0]

                    def employee_display_value(value):
                        if pd.isna(value) or not str(value).strip():
                            return "—"
                        return str(value)

                    with st.container(border=True):
                        st.subheader(str(employee_data["Name"]))
                        st.caption(f"Employee #{selected_employee_number}")

                        contact_col, role_col = st.columns(2)
                        with contact_col:
                            st.caption("Phone Number")
                            st.write(employee_display_value(employee_data["Phone Number"]))
                            st.caption("Email Address")
                            st.write(employee_display_value(employee_data["Email Address"]))
                        with role_col:
                            st.caption("Craft")
                            st.write(employee_display_value(employee_data["Craft"]))
                            st.caption("Shift")
                            st.write(employee_display_value(employee_data["Shift"]))

                        st.caption("Job Symbol")
                        st.write(employee_display_value(employee_data["Job Symbol"]))
                        if employee_display_value(employee_data["Notes"]) != "—":
                            st.caption("Notes")
                            st.write(employee_display_value(employee_data["Notes"]))
                else:
                    st.info("No active employee records.")

    if (
        selected_admin_section == "Employee availability & report-offs"
        and (IS_SUPERUSER or IS_ADMIN)
    ):
        with pages["Admin Panel"]:
            with st.container():
                review_flash = st.session_state.pop("request_review_flash", None)
                if review_flash:
                    st.success(review_flash)
                review_dates = st.date_input(
                    "Request dates from / to",
                    value=(date.today(), date.today() + timedelta(days=7)),
                    format="MM-DD-YYYY",
                    key="employee_request_date_range",
                )
                if (
                    not isinstance(review_dates, tuple) or len(review_dates) != 2
                    or review_dates[0] > review_dates[1]
                ):
                    st.info("Select a valid start and end date to review requests.")
                    st.stop()
                review_start, review_end = review_dates
                st.caption(
                    "Shows pending and reviewed requests for the selected request dates, "
                    "not submission dates. Weekly availability uses its saved request date."
                )
                calloff_container = st.container()
                availability_container = st.container()
                calloff_header = calloff_container.container()
                availability_header = availability_container.container()
                availability_container.caption(
                    "Availability is already saved and usable for overtime offers. "
                    "Mark as reviewed only acknowledges the submission; it does not "
                    "assign work or send an offer."
                )
                review_settings = db_query(
                    "SELECT availability_auto_review FROM overtime.coverage_config WHERE config_id=1"
                )
                if review_settings.empty:
                    st.error("Availability review settings are missing.")
                    st.stop()
                if IS_SUPERUSER:
                    with availability_container.form("availability_auto_review_settings"):
                        auto_review = st.toggle(
                            "Automatically mark new availability as reviewed",
                            value=bool(review_settings.iloc[0]["availability_auto_review"]),
                            key="availability_auto_review_toggle",
                            help=(
                                "Applies to new availability submissions for all crafts, "
                                "even when this page is closed. Existing pending submissions "
                                "can be reviewed in bulk below. Report-offs remain manual."
                            ),
                        )
                        if st.form_submit_button("Save automatic review"):
                            try:
                                set_availability_auto_review(
                                    DATABASE_URL, enabled=auto_review,
                                    changed_by=CURRENT_USERNAME,
                                )
                                st.session_state["request_review_flash"] = (
                                    "Automatic review of new availability is on."
                                    if auto_review else "Automatic review of new availability is off."
                                )
                                st.rerun()
                            except (ValueError, PermissionError, psycopg.Error) as error:
                                st.error(f"Could not save automatic review: {error}")
                else:
                    availability_container.caption(
                        "Automatic review of new availability: "
                        + ("on" if review_settings.iloc[0]["availability_auto_review"] else "off")
                        + ". A Supervisor can change this setting."
                    )
                pending_df = db_query(
                    """
                    SELECT r.id AS "Request #", u.employee_number AS "Employee Number",
                           u.name AS "Employee", r.request_type AS "Type",
                           r.request_date AS "Date", r.reason AS "Reason",
                           r.shift AS "Shift", COALESCE(r.craft, u.craft) AS "Craft",
                           r.availability_day AS "Availability Day",
                           r.repeats_weekly AS "Repeats Weekly",
                           r.notification_method AS "Notify Via",
                           r.notes AS "Notes", r.submitted_at AS "Submitted"
                    FROM overtime.requests AS r
                    JOIN overtime.users AS u ON u.employee_number = r.employee_number
                    WHERE r.status = 'pending'
                      AND r.request_date BETWEEN COALESCE(%s::date, '-infinity'::date)
                                             AND COALESCE(%s::date, 'infinity'::date)
                      AND (
                          %s
                          OR EXISTS (
                              SELECT 1
                              FROM overtime.craft_coordinators AS cc
                              JOIN overtime.user_accounts AS coordinator
                                ON coordinator.username = cc.coordinator_username
                              WHERE cc.craft_name = COALESCE(r.craft, u.craft)
                                AND cc.coordinator_username = %s
                                AND coordinator.role = 'admin'
                                AND coordinator.is_active
                          )
                      )
                    ORDER BY r.request_date, COALESCE(r.craft, u.craft), r.submitted_at, r.id
                    """,
                    (review_start, review_end, IS_SUPERUSER, CURRENT_USERNAME),
                )
                availability_count = (
                    int((pending_df["Type"] == "overtime").sum())
                    if not pending_df.empty else 0
                )
                calloff_count = (
                    int((pending_df["Type"] == "report_off").sum())
                    if not pending_df.empty else 0
                )
                calloff_header.subheader(
                    f"Call-offs & time off - coverage needed ({calloff_count})"
                )
                calloff_header.caption(
                    "Employees reporting they will be absent. Review each report and "
                    "select Find coverage to create its coverage job. "
                    "Scheduled days off do not need a coverage job."
                )
                availability_header.subheader(
                    f"Overtime availability - willing to work ({availability_count})"
                )
                if availability_container.button(
                    f"Mark all availability as reviewed ({availability_count})",
                    key="bulk_review_availability",
                    disabled=availability_count == 0,
                    help="Acknowledges pending availability in the current date filter only. Does not process report-offs.",
                ):
                    try:
                        reviewed_count = review_availability_requests(
                            DATABASE_URL, reviewed_by=CURRENT_USERNAME,
                            start_date=review_start, end_date=review_end,
                        )
                        st.session_state["request_review_flash"] = (
                            f"{reviewed_count} availability submissions marked as reviewed."
                        )
                        st.rerun()
                    except (ValueError, PermissionError, psycopg.Error) as error:
                        st.error(f"Could not review availability: {error}")
                if pending_df.empty:
                    st.info("No pending requests.")
                for request_type, section_container in (
                    ("report_off", calloff_container),
                    ("overtime", availability_container),
                ):
                    section_requests = (
                        pending_df.loc[pending_df["Type"] == request_type]
                        if not pending_df.empty else pending_df
                    )
                    if section_requests.empty:
                        section_container.info(
                            "No pending call-offs or time-off reports for the selected dates."
                            if request_type == "report_off"
                            else "No pending availability submissions for the selected dates."
                        )
                        continue
                    column_widths = [2.4, 1.5, 1.1, 1.3, 1.3]
                    daily_counts = section_requests.groupby("Date").size()
                    previous_date = None
                    previous_craft = None
                    day_expander = None
                    for _, request in section_requests.iterrows():
                        if request["Date"] != previous_date:
                            previous_date = request["Date"]
                            previous_craft = None
                            request_count = daily_counts[previous_date]
                            day_expander = section_container.expander(
                                previous_date.strftime("%A %m-%d-%Y"),
                                expanded=False,
                                key=f"employee_requests_{request_type}_day_{previous_date.isoformat()}",
                                on_change="rerun",
                            )
                            if day_expander.open:
                                day_expander.caption(
                                    f"{request_count} pending "
                                    f"{'request' if request_count == 1 else 'requests'}"
                                )
                        if day_expander is None or not day_expander.open:
                            continue
                        request_craft = request["Craft"]
                        if request_craft != previous_craft:
                            day_expander.markdown(
                                f"#### {request_craft if pd.notna(request_craft) and request_craft else 'No craft'}"
                            )
                            previous_craft = request_craft
                        with day_expander.container(border=True):
                            row_columns = st.columns(
                                column_widths, vertical_alignment="center"
                            )
                            with row_columns[0]:
                                craft = display_craft(request_craft)
                                shift = request["Shift"]
                                st.write(
                                    f"**{request['Employee']}** · "
                                    f"{craft if pd.notna(craft) and craft else '—'} · "
                                    f"{shift if pd.notna(shift) and shift else '—'}"
                                )
                                request_day = request["Date"].strftime("%A %m-%d-%Y")
                                action = (
                                    "reported off on"
                                    if request["Type"] == "report_off"
                                    else "is available for overtime on"
                                )
                                st.caption(
                                    f"#{request['Employee Number']} {action} {request_day}"
                                )
                            with row_columns[1]:
                                reason = request["Reason"]
                                st.write(
                                    reason if pd.notna(reason) and reason else "—"
                                )
                            if request["Type"] == "overtime":
                                row_columns[1].caption(
                                    f"Availability: "
                                    f"{display_availability(request['Availability Day'], request['Repeats Weekly'], request['Date'])} · "
                                    f"Notify: {request['Notify Via'] or '—'}"
                                )
                            if pd.notna(request["Notes"]) and str(
                                request["Notes"]
                            ).strip():
                                row_columns[1].caption(request["Notes"])
                            row_columns[2].write(
                                pd.to_datetime(request["Submitted"]).strftime(
                                    "%m-%d-%Y %I:%M %p"
                                )
                            )
                            with row_columns[3]:
                                if st.button(
                                    "Find coverage"
                                    if request["Type"] == "report_off"
                                    else "Mark as reviewed",
                                    key=f"accept_{request['Request #']}",
                                    width="stretch",
                                ):
                                    try:
                                        st.session_state["request_review_flash"] = review_employee_request(
                                            DATABASE_URL,
                                            request_id=int(request["Request #"]),
                                            reviewed_by=CURRENT_USERNAME,
                                        )
                                        st.rerun()
                                    except (ValueError, PermissionError, psycopg.Error) as error:
                                        st.error(f"Could not record this request: {error}")
                            with row_columns[4]:
                                dismiss = st.toggle(
                                    "Dismiss duplicate/error",
                                    key=f"dismiss_{request['Request #']}",
                                )
                                if dismiss:
                                    st.caption(
                                        "Only for mistaken or duplicate submissions, "
                                        "not to deny an absence."
                                    )
                                    dismissal_reason = st.text_input(
                                        "Reason for dismissal",
                                        key=f"dismiss_reason_{request['Request #']}",
                                    ).strip()
                                    confirmed = st.checkbox(
                                        "Confirm this is a duplicate or error",
                                        key=f"confirm_dismiss_{request['Request #']}",
                                    )
                                    if st.button(
                                        "Confirm dismissal",
                                        key=f"deny_{request['Request #']}",
                                        disabled=not confirmed or not dismissal_reason,
                                        width="stretch",
                                    ):
                                        try:
                                            st.session_state["request_review_flash"] = review_employee_request(
                                                DATABASE_URL,
                                                request_id=int(request["Request #"]),
                                                reviewed_by=CURRENT_USERNAME,
                                                dismiss_reason=dismissal_reason,
                                            )
                                            st.rerun()
                                        except (ValueError, PermissionError, psycopg.Error) as error:
                                            st.error(f"Could not dismiss this request: {error}")
                reviewed_expander = st.expander(
                    "Reviewed Requests",
                    expanded=False,
                    key="reviewed_requests_expander",
                    on_change="rerun",
                )
                if reviewed_expander.open:
                    history_df = db_query(
                        """
                        SELECT r.id AS "Request #", r.employee_number AS "Employee Number",
                               r.request_type AS "Type", r.request_date AS "Date",
                               CASE r.status
                                   WHEN 'approved' THEN CASE
                                       WHEN r.request_type='overtime' THEN 'Reviewed'
                                       ELSE 'Recorded'
                                   END
                                   ELSE 'Dismissed / previously rejected'
                               END AS "Status", r.reviewed_by AS "Reviewed By",
                               CASE WHEN EXISTS (
                                   SELECT 1 FROM overtime.audit_log AS automatic
                                   WHERE automatic.event='availability_auto_reviewed'
                                     AND automatic.detail::jsonb->>'request_id'=r.id::text
                               ) THEN 'Automatic' ELSE 'Manual' END AS "Review method",
                               (SELECT audit.detail::jsonb->>'reason'
                                FROM overtime.audit_log AS audit
                                WHERE audit.event='request_dismissed'
                                  AND audit.detail::jsonb->>'request_id'=r.id::text
                                ORDER BY audit.id DESC LIMIT 1) AS "Dismissal reason",
                               r.reviewed_at AS "Reviewed At"
                        FROM overtime.requests AS r
                        JOIN overtime.users AS u ON u.employee_number = r.employee_number
                        WHERE r.status <> 'pending'
                          AND r.request_date BETWEEN COALESCE(%s::date, '-infinity'::date)
                                                 AND COALESCE(%s::date, 'infinity'::date)
                          AND (
                              %s
                              OR EXISTS (
                                  SELECT 1
                                  FROM overtime.craft_coordinators AS cc
                                  JOIN overtime.user_accounts AS coordinator
                                    ON coordinator.username = cc.coordinator_username
                                  WHERE cc.craft_name = COALESCE(r.craft, u.craft)
                                    AND cc.coordinator_username = %s
                                    AND coordinator.role = 'admin'
                                    AND coordinator.is_active
                              )
                          )
                        ORDER BY r.reviewed_at ASC, r.id ASC
                        """,
                        (review_start, review_end, IS_SUPERUSER, CURRENT_USERNAME),
                    )
                    if history_df.empty:
                        st.info("No reviewed requests.")
                    else:
                        history_df["Date"] = pd.to_datetime(
                            history_df["Date"]
                        ).dt.strftime("%m-%d-%Y")
                        st.dataframe(history_df, width="stretch", hide_index=True)

if CURRENT_ROLE in ("superuser", "admin", "user"):
    with pages["Job Symbols"]:
        if IS_ADMIN or IS_SUPERUSER:
            with st.expander("My employee card"):
                render_user_profile()
            if IS_SUPERUSER:
                with st.expander("Add new employee"):
                    render_add_employee_form()
                render_delete_employee()
            render_employee_job_symbols()
            if IS_SUPERUSER:
                st.divider()
                render_job_symbol_catalog()
        else:
            render_user_profile()
if CURRENT_ROLE in ("superuser", "admin", "user"):
    with pages["User Panel"]:
        employee_df = db_query(
            "SELECT name, craft, shift FROM overtime.users WHERE employee_number=%s AND is_active",
            (CURRENT_EMPLOYEE,),
        )
        if employee_df.empty:
            if CURRENT_ROLE in ("superuser", "admin"):
                st.info(
                    "This account has no employee record. Employee-specific "
                    "requests are unavailable; shared coverage actions remain available."
                )
                render_coverage_notifications()
                render_coverage_admin_panel(show_absence_management=False)
            else:
                st.error("Your employee record is inactive. Contact an administrator.")
            st.stop()
        employee = employee_df.iloc[0]
        st.write(f"Employee: **{employee['name']}** · #{CURRENT_EMPLOYEE}")
        render_coverage_notifications()

        user_panel_sections = [
            "Available overtime",
            "Report off work",
            "Set days I am available to work",
        ]
        if CURRENT_ROLE in ("superuser", "admin"):
            user_panel_sections.append("Find Coverage")
        selected_user_section = st.segmented_control(
            "Choose an action",
            user_panel_sections,
            default="Available overtime",
            key="user_panel_section",
            width="stretch",
            wrap=True,
        )
        if selected_user_section == "Available overtime":
            render_my_overtime_history()

        if selected_user_section == "Report off work":
            st.subheader("Report off work")
            reason_type = st.selectbox(
                "I would like to take a",
                [
                    "Vacation Week",
                    "Vacation Day",
                    "Sick Day",
                    "Personal Day",
                    "FMLA",
                    "Training at another site",
                    "No Pay",
                    "Other",
                ],
                index=None,
                placeholder="Select a reason",
                key="report_off_reason",
            )
            with st.form("report_off_request", clear_on_submit=True):
                if reason_type == "Vacation Week":
                    request_dates = st.date_input(
                        "Vacation week",
                        value=(date.today(), date.today()),
                        help="Select the first and last day of the vacation week.",
                        format="MM-DD-YYYY",
                        key="vacation_week_dates",
                    )
                else:
                    request_dates = st.date_input(
                        "Day off",
                        value=date.today(),
                        format="MM-DD-YYYY",
                        key="single_day_off_date",
                    )
                notes = st.text_input("Notes", width="stretch")
                st.info(
                    f"Your {reason_type or 'time off'} request will be reported. "
                    "Management will review and determine any applicable pay."
                )
                if st.form_submit_button("Submit report-off request"):
                    if reason_type is None:
                        st.error("Select a reason for reporting off.")
                    else:
                        valid_dates = True
                        if reason_type == "Vacation Week":
                            if (
                                not isinstance(request_dates, tuple)
                                or len(request_dates) != 2
                                or request_dates[0] is None
                                or request_dates[1] is None
                                or request_dates[0] > request_dates[1]
                            ):
                                st.error(
                                    "Select the start and end dates for the vacation week."
                                )
                                valid_dates = False
                            else:
                                start_date, end_date = request_dates
                                requested_dates = [
                                    start_date + timedelta(days=offset)
                                    for offset in range((end_date - start_date).days + 1)
                                ]
                        else:
                            requested_dates = [request_dates]
                        if valid_dates:
                            reason = reason_type
                            request_group_id = (
                                secrets.token_hex(16)
                                if reason_type == "Vacation Week"
                                else None
                            )
                            request_rows = [
                                (
                                    CURRENT_EMPLOYEE,
                                    request_date,
                                    reason,
                                    notes.strip(),
                                    request_group_id,
                                )
                                for request_date in requested_dates
                            ]
                            with psycopg.connect(DATABASE_URL) as conn:
                                with conn.cursor() as cursor:
                                    cursor.executemany(
                                        """
                                        INSERT INTO overtime.requests
                                            (employee_number, request_type, request_date,
                                             reason, notes, request_group_id)
                                        VALUES (%s, 'report_off', %s, %s, %s, %s)
                                        """,
                                        request_rows,
                                    )
                                    own_craft = cursor.execute(
                                        "SELECT craft FROM overtime.users "
                                        "WHERE employee_number=%s",
                                        (CURRENT_EMPLOYEE,),
                                    ).fetchone()
                                    if own_craft and own_craft[0]:
                                        notify_craft_admins(
                                            cursor,
                                            own_craft[0],
                                            f"{employee['name']} reported off for "
                                            f"{min(requested_dates):%m-%d-%Y}"
                                            + (
                                                f" through {max(requested_dates):%m-%d-%Y}"
                                                if len(requested_dates) > 1
                                                else ""
                                            )
                                            + ". Open Find Coverage to fill the job.",
                                        )
                            st.success(
                                f"Report-off request submitted for "
                                f"{len(request_rows)} day(s)."
                            )
                            st.rerun()

        if selected_user_section == "Available overtime":
            availability_count = db_query(
                "SELECT COUNT(*) AS n FROM overtime.requests "
                "WHERE employee_number=%s AND request_type='overtime' "
                "AND status<>'rejected'",
                (CURRENT_EMPLOYEE,),
            ).iloc[0]["n"]
            if not availability_count:
                st.warning(
                    "You have set your available days to none, so you will not "
                    "be offered overtime. To change this, open \"Set days I am "
                    "available to work\"."
                )
            render_coverage_responses()
            st.divider()

        if selected_user_section == "Set days I am available to work":
            st.subheader("Set days I am available to work")
            shift_labels = ["6-2", "2-10", "10-6"]
            shift_values = {
                "6-2": "6-2PM",
                "2-10": "2-10PM",
                "10-6": "10-6AM",
            }
            shift_labels_by_value = {value: label for label, value in shift_values.items()}
            st.caption(
                "For each day, tap every shift you could work, including on your "
                "days off. Tap all three for any shift. Leave a day empty if you "
                "are not available."
            )
            notification_options = ["Email", "Text", "Both"]
            current_week_start = date.today() - timedelta(days=date.today().weekday())
            saved_availability = db_query(
                """
                SELECT availability_day, shift, notification_method,
                       COALESCE(repeats_weekly, FALSE) AS repeats_weekly
                FROM overtime.requests
                WHERE employee_number=%s
                  AND request_type='overtime'
                  AND status<>'rejected'
                  AND availability_day IS NOT NULL
                  AND (COALESCE(repeats_weekly, FALSE) OR request_date>=%s)
                ORDER BY submitted_at DESC, id DESC
                """,
                (CURRENT_EMPLOYEE, current_week_start),
            )
            saved_shift_by_day = {}
            for _, saved_row in saved_availability.iterrows():
                label = shift_labels_by_value.get(saved_row["shift"])
                if label:
                    saved_shift_by_day.setdefault(
                        saved_row["availability_day"], []
                    ).append(label)
            saved_repeats_weekly = (
                bool(saved_availability.iloc[0]["repeats_weekly"])
                if not saved_availability.empty
                else False
            )
            saved_notification = (
                saved_availability.iloc[0]["notification_method"]
                if not saved_availability.empty
                else None
            )
            never_available_option = "I am never available for overtime."
            all_overtime_key = f"overtime_all_available_{CURRENT_EMPLOYEE}"
            st.session_state.setdefault(
                all_overtime_key,
                all(
                    set(
                        saved_availability.loc[
                            (saved_availability["availability_day"] == weekday)
                            & saved_availability["repeats_weekly"].astype(bool),
                            "shift",
                        ]
                    ) == set(shift_values.values())
                    for weekday in AVAILABILITY_DAYS
                ),
            )

            def select_all_overtime():
                if st.session_state[all_overtime_key]:
                    st.session_state["overtime_availability_frequency"] = "Every week"
                    for weekday in AVAILABILITY_DAYS:
                        st.session_state[
                            f"overtime_availability_{CURRENT_EMPLOYEE}_{weekday}"
                        ] = shift_labels

            all_overtime = st.toggle(
                "Send me all overtime that comes available",
                key=all_overtime_key,
                on_change=select_all_overtime,
                help="Available every day and shift, every week. Submit to save. "
                "Offers still follow normal craft, schedule, rest, and ranking rules.",
            )
            if all_overtime:
                st.caption(
                    "All days and shifts are selected, every week. This does not "
                    "broadcast every opening or automatically accept offers. "
                    "Select a contact method and Submit to save."
                )

            def reset_days_if_never_available():
                if (
                    st.session_state["overtime_availability_frequency"]
                    == never_available_option
                ):
                    st.session_state[all_overtime_key] = False
                    for day in AVAILABILITY_DAYS:
                        st.session_state[
                            f"overtime_availability_{CURRENT_EMPLOYEE}_{day}"
                        ] = []
                    with psycopg.connect(DATABASE_URL) as conn:
                        with conn.cursor() as cursor:
                            cursor.execute(
                                """
                                DELETE FROM overtime.requests
                                WHERE employee_number=%s
                                  AND request_type='overtime'
                                  AND status<>'rejected'
                                  AND availability_day IS NOT NULL
                                  AND (COALESCE(repeats_weekly, FALSE)
                                       OR request_date>=%s)
                                """,
                                (CURRENT_EMPLOYEE, current_week_start),
                            )
                    st.toast("Your overtime availability has been cleared.")
            repeat_option = st.radio(
                "Availability frequency",
                ["Just this week", "Every week", never_available_option],
                index=1 if saved_repeats_weekly else 0,
                horizontal=True,
                key="overtime_availability_frequency",
                on_change=reset_days_if_never_available,
                disabled=all_overtime,
            )
            repeats_weekly = all_overtime or repeat_option == "Every week"
            with st.form("overtime_request"):
                selected_availability = {}
                for day_index in range(0, len(AVAILABILITY_DAYS), 2):
                    day_columns = st.columns(2)
                    for column, weekday in zip(
                        day_columns, AVAILABILITY_DAYS[day_index : day_index + 2]
                    ):
                        day_key = (
                            f"overtime_availability_{CURRENT_EMPLOYEE}_"
                            f"{weekday}"
                        )
                        st.session_state.setdefault(
                            day_key,
                            saved_shift_by_day.get(weekday, []),
                        )
                        column.markdown(f"**{weekday}**")
                        selected_availability[weekday] = column.pills(
                            weekday,
                            shift_labels,
                            selection_mode="multi",
                            label_visibility="collapsed",
                            key=day_key,
                            disabled=all_overtime,
                        ) or []

                notification_method = st.radio(
                    "How would you like to be contacted?",
                    notification_options,
                    horizontal=True,
                    index=(
                        notification_options.index(saved_notification)
                        if saved_notification in notification_options
                        else None
                    ),
                    key="overtime_notification_method",
                )
                if st.form_submit_button("Submit"):
                    selected_days_and_shifts = [
                        (weekday, shift_values[selected_shift])
                        for weekday, selected_shifts in (
                            {day: shift_labels for day in AVAILABILITY_DAYS}
                            if all_overtime else selected_availability
                        ).items()
                        for selected_shift in selected_shifts
                        if selected_shift in shift_values
                    ]
                    if selected_days_and_shifts and notification_method is None:
                        st.error("Select Email, Text, or Both for notifications.")
                    else:
                        request_rows = [
                            (
                                CURRENT_EMPLOYEE,
                                get_availability_date(weekday, repeats_weekly),
                                shift_option,
                                employee["craft"],
                                weekday,
                                repeats_weekly,
                                notification_method,
                            )
                            for weekday, shift_option in selected_days_and_shifts
                        ]
                        with psycopg.connect(DATABASE_URL) as conn:
                            with conn.cursor() as cursor:
                                cursor.execute(
                                    """
                                    DELETE FROM overtime.requests
                                    WHERE employee_number=%s
                                      AND request_type='overtime'
                                      AND status<>'rejected'
                                      AND availability_day IS NOT NULL
                                      AND (COALESCE(repeats_weekly, FALSE)
                                           OR request_date>=%s)
                                    """,
                                    (CURRENT_EMPLOYEE, current_week_start),
                                )
                                if request_rows:
                                    cursor.executemany(
                                        """
                                        INSERT INTO overtime.requests
                                            (employee_number, request_type, request_date,
                                             shift, craft, availability_day,
                                             repeats_weekly, notification_method)
                                        VALUES (%s, 'overtime', %s, %s, %s, %s, %s, %s)
                                        """,
                                        request_rows,
                                    )
                        st.success(
                            "Your preferred days you can work overtime are set."
                            if request_rows
                            else "Your preferred days you can work overtime are cleared."
                        )

        if selected_user_section == "Find Coverage":
            render_coverage_admin_panel(show_absence_management=False)

        if selected_user_section in (
            "Report off work",
            "Set days I am available to work",
        ):
            st.divider()
            my_requests = db_query(
                """
                SELECT r.id AS "Request #", r.request_type AS "Type",
                       r.request_date AS "Date", r.reason AS "Reason",
                       r.shift AS "Shift", COALESCE(r.craft, u.craft) AS "Craft",
                       r.availability_day AS "Availability Day",
                       r.repeats_weekly AS "Repeats Weekly",
                       r.notification_method AS "Notify Via",
                       r.status AS "Status", r.notes AS "Notes",
                       r.submitted_at AS "Submitted",
                       r.request_group_id AS "Request Group"
                FROM overtime.requests AS r
                LEFT JOIN overtime.users AS u ON u.employee_number=r.employee_number
                WHERE r.employee_number=%s
                ORDER BY r.submitted_at DESC
                """,
                (CURRENT_EMPLOYEE,),
            )
            my_requests = my_requests[my_requests["Type"] == "report_off"]
            if selected_user_section == "Set days I am available to work":
                saved_summary = {}
                fresh_availability = db_query(
                    """
                    SELECT availability_day, shift,
                           COALESCE(repeats_weekly, FALSE) AS repeats_weekly
                    FROM overtime.requests
                    WHERE employee_number=%s AND request_type='overtime'
                      AND status<>'rejected' AND availability_day IS NOT NULL
                      AND (COALESCE(repeats_weekly, FALSE) OR request_date>=%s)
                    """,
                    (CURRENT_EMPLOYEE, current_week_start),
                )
                for _, saved in fresh_availability.iterrows():
                    short = shift_labels_by_value.get(saved["shift"])
                    if short:
                        saved_summary.setdefault(saved["availability_day"], []).append(short)
                st.subheader("My current availability")
                if not saved_summary:
                    st.info("You have not set any available days.")
                else:
                    weekly_days = [
                        d for d in AVAILABILITY_DAYS
                        if d in set(
                            fresh_availability.loc[
                                fresh_availability["repeats_weekly"].astype(bool),
                                "availability_day",
                            ]
                        )
                    ]
                    once_days = [d for d in AVAILABILITY_DAYS if d in saved_summary and d not in weekly_days]

                    for weekday in AVAILABILITY_DAYS:
                        if weekday in saved_summary:
                            shifts = sorted(saved_summary[weekday], key=shift_labels.index)
                            how_often = (
                                "every week" if weekday in weekly_days else "this week only"
                            )
                            st.write(
                                f"**{weekday}** {', '.join(shifts)} "
                                f"({'any shift, ' if len(shifts) == 3 else ''}{how_often})"
                            )
            else:
                st.subheader("My days off")
            if selected_user_section == "Set days I am available to work":
                pass
            elif my_requests.empty:
                st.info("You have not reported any days off.")
            else:
                displayed_groups = set()
                display_rows = []
                vacation_week_ranges = {}
                for _, request in my_requests.iterrows():
                    request_group_id = request["Request Group"]
                    if pd.notna(request_group_id):
                        if request_group_id in displayed_groups:
                            continue
                        displayed_groups.add(request_group_id)
                        grouped_requests = my_requests[
                            my_requests["Request Group"] == request_group_id
                        ]
                        week_dates = sorted(
                            pd.to_datetime(grouped_requests["Date"]).dt.date.tolist()
                        )
                        start_date, end_date = week_dates[0], week_dates[-1]
                        date_display = (
                            f"{start_date.strftime('%a')} {start_date.month}-{start_date.day} "
                            f"to {end_date.strftime('%a')} {end_date.month}-{end_date.day}"
                        )
                        if start_date.year != end_date.year:
                            date_display += f" {end_date.year}"
                        vacation_week_ranges[request_group_id] = date_display
                        statuses = grouped_requests["Status"].dropna().unique()
                        status_display = (
                            statuses[0].title() if len(statuses) == 1 else "Mixed"
                        )
                    else:
                        date_display = request["Date"].strftime("%m-%d-%Y")
                        status_display = request["Status"].title()
                    display_rows.append(
                        {
                            "Type": display_request_type(
                                request["Type"], request["Reason"]
                            ),
                            "Date": (
                                display_availability(
                                    request["Availability Day"],
                                    request["Repeats Weekly"],
                                    request["Date"],
                                )
                                if request["Type"] == "overtime"
                                else date_display
                            ),
                            "Reason": request["Reason"],
                            "Shift": request["Shift"],
                            "Craft": display_craft(request["Craft"]),
                            "Notify Via": request["Notify Via"],
                            "Status": status_display,
                            "Submitted": request["Submitted"],
                        }
                    )
                my_requests_display_df = pd.DataFrame(display_rows)
                st.dataframe(
                    my_requests_display_df,
                    width="stretch",
                    hide_index=True,
                )
                cards_shown = set()
                for _, request in my_requests.iterrows():
                    request_id = int(request["Request #"])
                    card_group_id = request["Request Group"]
                    if pd.notna(card_group_id):
                        if card_group_id in cards_shown:
                            continue
                        cards_shown.add(card_group_id)
                    request_reason = (
                        "" if pd.isna(request["Reason"]) else str(request["Reason"])
                    )
                    request_shift = (
                        "" if pd.isna(request["Shift"]) else str(request["Shift"])
                    )
                    request_craft = (
                        "" if pd.isna(request["Craft"]) else str(request["Craft"])
                    )
                    request_availability_day = request["Availability Day"]
                    request_repeats_weekly = request["Repeats Weekly"]
                    request_notification_method = request["Notify Via"]
                    request_notes = (
                        "" if pd.isna(request["Notes"]) else str(request["Notes"])
                    )
                    request_group_id = request["Request Group"]
                    request_date_display = (
                        display_availability(
                            request_availability_day,
                            request_repeats_weekly,
                            request["Date"],
                        )
                        if request["Type"] == "overtime"
                        else (
                            vacation_week_ranges[request_group_id]
                            if pd.notna(request_group_id)
                            else request["Date"].strftime("%A, %m-%d-%Y")
                        )
                    )
                    request_status_display = {
                        "pending": "Reported / awaiting processing",
                        "approved": "Recorded",
                        "rejected": "Dismissed / previously rejected",
                    }.get(request["Status"], request["Status"].title())
                    with st.container(border=True):
                        st.write(
                            f"**{request['Type'].replace('_', ' ').title()} · "
                            f"{request_date_display} · "
                            f"{request_status_display}**"
                        )
                        st.write(
                            f"Reason: {request_reason or '—'} · "
                            f"Shift: {request_shift or '—'} · "
                            f"Craft: {display_craft(request_craft) or '—'}"
                        )
                        if request_notes:
                            st.caption(request_notes)

                        if request["Status"] == "pending":
                            is_week = pd.notna(request_group_id)
                            if is_week:
                                st.caption(
                                    "To change a vacation week, cancel it and "
                                    "submit a new one."
                                )
                            with st.expander(
                                "Modify request",
                                key=f"modify_request_{request_id}",
                            ) if not is_week else contextlib.nullcontext():
                              if not is_week:
                                with st.form(f"edit_request_{request_id}"):
                                    if request["Type"] == "report_off":
                                        edited_date = st.date_input(
                                            "Requested day",
                                            value=request["Date"],
                                            format="MM-DD-YYYY",
                                            key=f"edit_request_date_{request_id}",
                                        )
                                        reason_options = [
                                            "Vacation Week",
                                            "Vacation Day",
                                            "Sick Day",
                                            "Personal Day",
                                            "No Pay",
                                            "Other",
                                        ]
                                        current_reason = request_reason or "Other"
                                        if current_reason not in reason_options:
                                            reason_options.append(current_reason)
                                        edited_reason = st.selectbox(
                                            "I would like to take a",
                                            reason_options,
                                            index=reason_options.index(current_reason),
                                            key=f"edit_request_reason_{request_id}",
                                        )
                                        edited_notes = st.text_input(
                                            "Notes",
                                            value=request_notes,
                                            width="stretch",
                                            key=f"edit_request_notes_{request_id}",
                                        )
                                        edited_shift = None
                                        edited_symbol = None
                                    else:
                                        edited_reason = request["Reason"]
                                        repeat_options = [
                                            "Just this week",
                                            "Every week",
                                        ]
                                        current_repeat_option = (
                                            "Every week"
                                            if pd.notna(request_repeats_weekly)
                                            and bool(request_repeats_weekly)
                                            else "Just this week"
                                        )
                                        edited_repeat_option = st.radio(
                                            "Availability frequency",
                                            repeat_options,
                                            index=repeat_options.index(
                                                current_repeat_option
                                            ),
                                            horizontal=True,
                                            key=f"edit_request_repeat_{request_id}",
                                        )
                                        edited_repeats_weekly = (
                                            edited_repeat_option == "Every week"
                                        )
                                        edited_weekday_options = WEEKDAY_OPTIONS
                                        current_availability_day = (
                                            request_availability_day
                                            if request_availability_day in WEEKDAY_OPTIONS
                                            else request["Date"].strftime("%A")
                                        )
                                        if (
                                            current_availability_day
                                            not in edited_weekday_options
                                        ):
                                            edited_weekday_options = [
                                                current_availability_day,
                                                *edited_weekday_options,
                                            ]
                                        edited_availability_day = st.radio(
                                            "Day of the week I am available",
                                            edited_weekday_options,
                                            index=edited_weekday_options.index(
                                                current_availability_day
                                            ),
                                            horizontal=True,
                                            key=f"edit_request_day_{request_id}",
                                        )
                                        notification_options = [
                                            "Email",
                                            "Text",
                                            "Both",
                                        ]
                                        current_notification_method = (
                                            request_notification_method
                                            if request_notification_method
                                            in notification_options
                                            else None
                                        )
                                        edited_notification_method = st.radio(
                                            "Notify me by",
                                            notification_options,
                                            index=(
                                                notification_options.index(
                                                    current_notification_method
                                                )
                                                if current_notification_method
                                                else None
                                            ),
                                            horizontal=True,
                                            key=f"edit_request_notification_{request_id}",
                                        )
                                        edited_shift = st.radio(
                                            "Shift",
                                            SHIFT_OPTIONS,
                                            index=(
                                                SHIFT_OPTIONS.index(request_shift)
                                                if request_shift in SHIFT_OPTIONS
                                                else 0
                                            ),
                                            horizontal=True,
                                            key=f"edit_request_shift_{request_id}",
                                        )
                                        edited_date = get_availability_date(
                                            edited_availability_day,
                                            edited_repeats_weekly,
                                        )
                                        edited_notes = st.text_area(
                                            "Notes",
                                            value=request_notes,
                                            key=f"edit_request_notes_{request_id}",
                                        )

                                    if st.form_submit_button("Save changes"):
                                        if request["Type"] == "report_off":
                                            db_execute(
                                                """
                                                UPDATE overtime.requests
                                                SET request_date=%s, reason=%s, notes=%s
                                                WHERE id=%s AND employee_number=%s
                                                  AND status='pending'
                                                """,
                                                (
                                                    edited_date,
                                                    edited_reason,
                                                    edited_notes.strip(),
                                                    request_id,
                                                    CURRENT_EMPLOYEE,
                                                ),
                                            )
                                        elif edited_notification_method is None:
                                            st.error(
                                                "Select Email, Text, or Both for notifications."
                                            )
                                        else:
                                            db_execute(
                                                """
                                                UPDATE overtime.requests AS r
                                                SET request_date=%s, shift=%s, notes=%s,
                                                    craft=u.craft,
                                                    availability_day=%s,
                                                    repeats_weekly=%s,
                                                    notification_method=%s
                                                FROM overtime.users AS u
                                                WHERE r.id=%s AND r.employee_number=%s
                                                  AND r.employee_number=u.employee_number
                                                  AND r.status='pending'
                                                """,
                                                (
                                                    edited_date,
                                                    edited_shift,
                                                    edited_notes.strip(),
                                                    edited_availability_day,
                                                    edited_repeats_weekly,
                                                    edited_notification_method,
                                                    request_id,
                                                    CURRENT_EMPLOYEE,
                                                ),
                                            )
                                        st.success("Request updated.")
                                        st.rerun()

                            confirm_cancel = st.checkbox(
                                "Confirm cancellation",
                                key=f"confirm_cancel_request_{request_id}",
                            )
                            if st.button(
                                "Cancel request",
                                disabled=not confirm_cancel,
                                key=f"cancel_request_{request_id}",
                            ):
                                db_execute(
                                    """
                                    DELETE FROM overtime.requests
                                    WHERE employee_number=%s AND status='pending'
                                      AND (id=%s OR (%s::text IS NOT NULL
                                           AND request_group_id=%s))
                                    """,
                                    (
                                        CURRENT_EMPLOYEE,
                                        request_id,
                                        request_group_id if is_week else None,
                                        request_group_id if is_week else None,
                                    ),
                                )
                                st.success("Pending request canceled.")
                                st.rerun()

render_site_notice()
