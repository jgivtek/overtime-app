# Foreman coverage portal

This app helps the Foremen group find coverage through a shared, visible board.
It is not a management portal or a formal overtime award system.

## Configure and run

1. Copy `.env.example` to `.env` and set a strong `POSTGRES_PASSWORD`.
   Optional SMTP settings enable email; notifications always remain available in-app.
   Email follows saved contact preferences. SMS delivery is not implemented.
2. Start PostgreSQL: `docker compose up -d postgres`.
3. For an initial SQLite migration, run `docker compose run --rm db-migrate`.
   Existing SQLite files are retained as backups; unchanged migrations are skipped.
4. Start the app and notification worker:
   `docker compose up -d --build overtime-app coverage-worker`.

The dashboard is at `http://localhost:8501`; PostgreSQL is bound locally to port
5433. Data persists in the `overtime_postgres_data` Docker volume.
The existing `coverage_config.report_timezone` must contain a valid IANA time
zone, such as `America/New_York`. There are no in-app configuration controls.

On iPhone, use Share > Add to Home Screen. Android users can add the portal from
the browser menu.

The portal adapts to phones and PCs. Phone navigation uses a compact two-column
layout, calendar weeks stay in a seven-day grid, and job/history/totals records
appear as readable cards instead of wide tables. PCs retain tables. Touch actions
are at least 44 pixels high and confirmation/save buttons fill the available width.
The sidebar starts collapsed. No employee data or workflow is changed by the layout.

## Access

Only active accounts linked to active employees in the **Foremen** craft can use
the portal. Existing account roles are retained for history but grant no
management access. Non-foreman accounts and employee records are preserved, not
deleted. No Supervisor/Admin accounts are bootstrapped.

Sign in with employee number and password. Existing Foremen roster entries can
register after verifying their name. New Foremen registrations require a valid
`SMV-00-SS`-style job symbol, regular shift, email, and password. Employee numbers
999100-999999 remain reserved. Passwords are not emailed; existing password-help
and password-change flows remain available.

## Coverage workflow

1. **Report off work:** select a day or range and a private reason. Every scheduled
   working shift immediately creates a shared coverage job, without review.
   Days off from the job-symbol suffix do not create openings. Existing split
   schedule overrides are respected. Duplicate reports are rejected.
2. **Overtime needed:** all foremen see Foremen jobs. The board shows when a job was reported,
   its date, shift, absent foreman, job symbol, and covering foreman. Absence
   reasons and private notes are not shared. The board refreshes every 30 seconds.
   The summary and Refresh jobs button appear below the jobs and details. The
   summary counts upcoming open and covered jobs across all dates.
   **By date** is the first and default view, displaying a selectable month with
   open/covered counts on each day. It hides past dates and shifts once they start.
   **Open jobs** lists unfilled needs that have not started; tap a day to see
   its shifts and use the same interest/confirmation controls.
   Red means at least one job needs coverage; green means there are covered jobs
   and none remain open. Empty or cancellation-only dates stay neutral. The
   selected date has an outline; text counts remain visible independently of color.
   A color legend appears above the calendar. Each date is one full-cell button,
   with the day number and open, filled and cancelled counts on separate lines.
   Tapping the counts or any other area of the button selects the date. Phone
   spacing and count text are compact so all seven days fit across the screen.
   Neutral, red and green date cells have the same height and width within each row.
   The header shows month and year, with Previous month, Next month, and
   This month controls. Navigation carries across year boundaries; earlier months
   are available in History.
   **History** uses the same month navigation and date selection, showing only
   covered and cancelled jobs and unfilled shifts that have started. No records
   are removed.
3. **Put my name in:** express interest without committing. Saved availability is
   displayed as a guide, not a prerequisite; specific interest indicates
   availability for that opening.
4. **Priority:** the eligible interested foreman with the lowest credited
   overtime hours is preferred. Numeric employee number breaks ties:
   **lower employee number means higher seniority**.
5. **Confirm I'll work:** only the foreman with the active confirmation window can
   confirm. The job becomes covered and the shift hours are credited immediately.
   Confirmation is a commitment to work; attendance is assumed, not verified.
   Concurrent confirmations are serialized and eligibility/ranking are rechecked.

Regular-shift overlap (including overnight shifts), reported time off, and
confirmed-coverage overlap prevent interest/confirmation. This foreman-only
model has no managerial six-day approval or electrician-specific approval flow.
There are no automatic awards or post-confirmation bumping. Any eligible foreman
can express interest until shift start, unless already skipped for that job.
The first eligible interested foreman gets a confirmation window based on lead
time when their turn starts:

| Time until shift starts | Confirmation window |
| --- | --- |
| More than 24 hours | 12 hours |
| 6 through 24 hours | 2 hours |
| Less than 6 hours | 30 minutes, capped at shift start |

The clock starts immediately when the foreman becomes first in line, not when
they open the app. The deadline is fixed for that turn and is shown in Overtime
needed and My overtime. An in-app notification is created; email follows existing
SMTP/contact settings. New interest does not bump an active confirmation window.
**Pass on this job** or timeout advances to the lowest-hours, highest-seniority
eligible waiting foreman, who receives a new lead-time-based window. Passing,
timing out or becoming ineligible skips that foreman for this job without charging
hours; the interest record and outcome stay in personal history. A skipped foreman
cannot rejoin the same job. The worker checks every 30 seconds and both coverage
views also refresh windows; deadlines are rechecked transactionally at confirmation.
Unfilled jobs remain visible after shift start but cannot be newly confirmed.

Lead time is shown on the board. Cancellation/reopening rules remain
undecided and are not implemented. Confirmed coverage cannot be cancelled or
bumped through this portal.

## Personal views and totals

- **My availability:** save any combination of the three shifts on each weekday,
  just this week or repeating weekly. A single option saves all days/shifts every
  week. Clearing selections and saving clears availability.
- **My overtime:** upcoming confirmed coverage appears first with job details,
  shift start/end times in the site time zone, and a countdown refreshed every
  minute. Overnight coverage remains here until the shift ends and shows
  "In progress" after it starts. Unconfirmed interest appears separately from
  past overtime and closed jobs. These are on-page reminders, not new push
  notifications. Your personal credited total appears below the lists; historical outcomes remain visible.
  When it is your turn, a deadline reminder and Confirm I'll work / Pass on this job
  buttons appear above your interested jobs.
- **My information:** update your own name, contact details, Foremen job symbol,
  and regular shift. Employee number and craft cannot be changed here.
- **Overtime totals:** a separate tab shows every active foreman's name, employee
  number and Hour totals, ordered by hours then numeric
  employee number. Your row is highlighted and marked You. The list refreshes
  every 30 seconds and is no longer duplicated below Overtime needed.
  Declines and cancelled/no-show assignments do not contribute to
  current totals; ledger history is preserved. Existing reset history is
  respected, with no new reset controls or automatic reset period.
  The report shows the latest reset date/time, or All recorded overtime if never
  reset. Hour totals include confirmed future assignments, not verified hours worked.
  Below the totals, **View overtime history** lets you choose a foreman
  (defaulting to yourself). It shows each job, shift, recorded hours, status,
  recording time, and hours counting toward the current total. Cancelled,
  declined, no-show and pre-reset entries remain visible but count as zero.

On first startup, the foreman migration posts existing non-dismissed Foremen
report-offs that need coverage, preserves confirmed assignments/history, stops
legacy pending offers, and disables automatic fallback/broadcasts. Other crafts'
historical records are retained but are not shown. The coverage worker advances
confirmation windows and sends notifications; it never assigns work without confirmation.

## Validation

Run existing tests: `python -m unittest discover -p "test_*.py"`.
For the PostgreSQL and Streamlit foreman tests, set `DATABASE_URL` and
`FOREMAN_INTEGRATION_TESTS=1`, then run
`python -m unittest test_foreman_coverage`.
Integration fixtures and their notifications/assignments are rolled back; no
test employee records persist. Run against a test database where possible.

## Cloudflare availability

Cloudflare error **1033** means there is no healthy tunnel connector. Check the
Cloudflare tunnel process/task separately from the app:

- Local app health: `http://127.0.0.1:8501/_stcore/health`.
- Start the existing Windows task: `Start-ScheduledTask -TaskName 'Overtime Cloudflare Tunnel'`.
- Confirm the task is running and the public hostname responds.

The existing Windows tunnel tasks use an interactive logon; they are not a
continuous system service. Reliable unattended hosting should use one
boot-starting connector with recovery configured. Avoid running duplicate tunnel
tasks unnecessarily. Tunnel downtime is distinct from a Streamlit container crash.
