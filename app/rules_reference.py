from datetime import datetime, timezone
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    ListFlowable,
    ListItem,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)


RULES_SECTIONS = (
    (
        "Role overview and access",
        "IMPLEMENTED",
        (
            "The application has three roles: User, Admin, and Supervisor. Crafts and job symbols describe work assignments and are separate from application permissions.",
            "User: Reports time off, saves overtime availability, and accepts or declines offers. Can edit their own pending requests and employee card, including name, contact details, job symbol, and shift. Only a Supervisor can change the employee number.",
            "Admin: Manages Find Coverage, Who Is Off, and Overtime Report for assigned crafts. Can create openings, send offers, cancel absence coverage, and edit employee work assignments within those crafts.",
            "Supervisor: Manages all crafts, accounts, and settings. Reviews employee report-offs, sets automatic availability review, and approves one-time workday exceptions. Can add or delete employees and manage job symbols.",
            "The protected Supervisor account (employee number 510070) cannot be edited, demoted, or deleted, and the last remaining Supervisor cannot be demoted or deleted. Supervisors can grant any permission level (Supervisor, Admin or User) from Set User Permissions; Admins can only assign Admin or User within their crafts and cannot change a Supervisor.",
        ),
    ),
    (
        "Current site behavior",
        "IMPLEMENTED",
        (
            "Admins and Supervisors can open the Admin Panel, User Panel, and shared Job Symbols tab. Users see the User Panel and their own employee card in Job Symbols.",
            "Admins are scoped to assigned crafts for employee configuration and permission changes. They cannot change employee numbers or Supervisor permissions. Supervisors manage all crafts and accounts.",
            "The Admin Panel is grouped into Operations, People & Access, and System. Employee availability & report-offs is a Supervisor Operations task. Admins see Find Coverage, Who Is Off, and Overtime Report. Account and craft coordination controls and System settings are Supervisor-only. Employee creation, editing, deletion, and the job-symbol catalog are on Job Symbols, with access limited by role.",
            "Availability means 'I am willing to work extra.' It can apply just this week or every week. Choosing 'I am never available for overtime' clears saved availability immediately.",
            "Send me all overtime that comes available saves all days and shifts every week after Submit. It does not guarantee an offer, send every opening to everyone, or accept work for the employee. Normal eligibility checks still apply.",
            "Current report-off reasons include Vacation Week, Vacation Day, Sick Day, Personal Day, FMLA, Training at another site, No Pay, and Other.",
            "Bring in an Extra Employee creates one opening for special work on one date and shift, in one craft. It does not replace an absent employee or cover a job symbol. It uses the normal offer and balance rules and does not appear on Who Is Off.",
            "Users can update their own name, contact details, job symbol, and shift. Craft and days off come from the job symbol. Employee number changes are not self-service.",
            "Job Symbols stores the employee's job symbol, days off, base shift, and optional different shifts for selected weekdays. The split-shift schedule is one job symbol with weekday groups assigned different hours.",
            "Users can view and respond to in-app coverage offers. Coverage notifications are also emailed by the worker when SMTP is configured, unless the employee chose Text only.",
            "Admins and Supervisors can create and cancel assigned absences within their permitted crafts. Scheduled absences create coverage slots. Candidates are ranked by accumulated coverage overtime hours, then numeric employee number.",
            "Coverage eligibility checks employee availability, non-dismissed employee-reported absences (including submissions awaiting processing), regular-shift overlap, open coverage conflicts, electrician work/rest limits, and the six-day Supervisor-approval requirement. A Supervisor-assigned absence by itself does not block overtime.",
            "Accepted and declined coverage hours appear in the on-demand report and balance. Accepted hours remain counted after cancellation or no-show.",
            "Automatic fallback is optional and configured by a Supervisor. After the configured timeout, the worker offers the job to the highest-ranked eligible candidate; a decline advances to the next eligible candidate when fallback applies. A configured report time zone is required for same-day automatic offers.",
            "Employee availability & report-offs separates two lists: Call-offs & time off - coverage needed ('I will be absent') and Overtime availability - willing to work ('I can work extra'). Each has its own count and expandable days. The calendar filters both lists and reviewed history by request date, not submission date.",
            "A report-off is not a request for permission to be absent. The Supervisor selects Find coverage to turn it into an opening for each scheduled workday. Existing coverage is reused to avoid duplicate jobs. A scheduled day off creates no opening. Who Is Off shows the absence even before a replacement is found.",
            "Availability is usable for offers as soon as it is saved. Mark as reviewed only acknowledges it; it does not create an opening or send an offer.",
            "Mark all availability as reviewed acknowledges pending availability within the selected dates. It leaves call-offs unchanged.",
            "Automatic availability review is off by default. A Supervisor can turn it on and save it for all crafts. It works when the page is closed but does not process existing pending submissions or report-offs. Reviewed Requests identifies automatic and manual reviews.",
            "Dismiss duplicate/error requires confirmation and an audited reason. Reports linked to active coverage must be resolved through Find Coverage before dismissal. Reviewed Requests retains processed submissions separately from the pending day lists.",
            "Make a request to cover a job creates absence coverage for a day or date range. Creating an opening does not send an offer.",
            "Send overtime offers - action required shows the shared date filter. Open jobs - send overtime offers shows openings that need offers, with counts by craft. An Admin or Supervisor selects an eligible employee and sends the offer.",
            "Awaiting responses means an offer has been sent but the job is not filled. The job is filled only when an employee accepts in Available overtime. Filled jobs shows accepted coverage.",
            "Who Is Off shows report-offs in a month calendar with craft selection, weekday labels, and selectable day details. Save calendar PDF downloads a printable calendar. The saved file can be printed or attached to an email outside the app.",
        ),
    ),
    (
        "Sign-in security and site contact",
        "IMPLEMENTED",
        (
            "Passwords: at least 10 characters, not a common password, not made of only one or two distinct characters, and may not contain the employee number. This applies to registering, changing a password, and resets.",
            "Lockout: 5 failed sign-ins on an account lock it for 15 minutes. An IP address with 15 failed sign-ins is also locked for 15 minutes. Each failed attempt adds a 1-second delay.",
            "Inactivity: a signed-in session ends automatically after 30 minutes without activity.",
            "Location: public-site sign-in is restricted to the United States. Public requests without a country, or from another country, are refused. Local access is handled separately.",
            "Automated clients: public requests with no browser identification, or that identify as a script, bot, or scanner, are refused.",
            "Audit log: sign-ins (successful, failed, blocked), sign-outs, inactivity sign-outs, password changes, permission changes, employee deletions, and job-symbol deletions are recorded with the time.",
            "Job symbols: unused symbols can be deleted only by selecting them individually and confirming the permanent-deletion checkbox. A symbol assigned to any employee cannot be deleted.",
            "Site contact: the sign-in page shows a note to contact management directly if there is a problem, with an email link to the site address admin@jgivtek.com. The shared coverage inbox must also be an @jgivtek.com address.",
        ),
    ),
    (
        "Coverage creation, cancellation, and history",
        "IMPLEMENTED",
        (
            "A Supervisor may assign an absence for any employee. The assignment is distinct from an employee-reported absence and records the Supervisor as its creator.",
            "A Supervisor-assigned absence immediately creates a coverage slot for each scheduled workday. Admins may review slots within their assigned crafts.",
            "Normal coverage offers are sent by an Admin or Supervisor. Candidate acceptance finalizes coverage. Only a Supervisor can approve the one-time exception beyond six consecutive workdays.",
            "Cancel an OT request cancels the absence's coverage, not its history. The affected employee and anyone with a pending or accepted offer are notified. Accepted hours stay in the balance. To change an absence, cancel it and create a replacement.",
            "Admins see the administrative note for an assigned absence. Supervisors can also see its full reason. Creation and cancellation events are recorded in history.",
        ),
    ),
    (
        "Coverage offers and candidate eligibility",
        "IMPLEMENTED",
        (
            "The employee keeps their job symbol during an absence. Each affected scheduled work period creates one unique temporary coverage slot for that job, date, and shift. Do not duplicate or overstaff the same slot.",
            "A slot is covered by one accepted candidate. A person cannot receive overlapping open/accepted coverage offers.",
            "Only an active employee in the same craft may cover a job in that craft. The offer must not overlap the employee's regular shift or an approved employee absence.",
            "For a split-shift employee, use the Job Symbols schedule for the specific weekday to identify their regular shift. Split shift means one job symbol with different regular hours on different weekday groups, not two periods in one day.",
            "The assigned cover sees which job they are covering. The affected employee receives an in-app coverage notice. Other Users do not see the general coverage roster.",
            "Admins receive eligible candidates ranked by coverage overtime balance, then numeric employee number. A decline reopens the slot and counts the scheduled hours in the candidate's balance.",
            "If an accepted cover is cancelled or marked no-show, retain the accepted hours, record the outcome, and reopen the slot. Other candidates are notified when someone accepts.",
            "If a need is cancelled, the slot is no longer active. Re-entering the need starts the coverage process again. A slot with no accepted/approved cover remains visible as unfilled (blanked).",
            "Automatic fallback offers one candidate at a time after the configured timeout; a decline immediately advances to the next eligible candidate.",
            "An Admin or Supervisor may manually broadcast to eligible candidates when enabled by the Supervisor. Broadcasts notify in-app and by email when SMTP is configured, subject to saved contact preferences.",
        ),
    ),
    (
        "Overtime balancing and work limits",
        "IMPLEMENTED",
        (
            "Rank eligible candidates by the fewest accumulated coverage overtime hours first, including declined hours. Use a lower numeric employee number as the seniority tie-breaker.",
            "Accepted hours accumulate until a Supervisor explicitly resets the balance. Once accepted, scheduled hours remain in the balance even if the employee later cancels or does not show.",
            "The report distinguishes declined, accepted, cancelled after acceptance, and no-show coverage. Declined hours and all accepted hours remain in the balance; Supervisors can reset balances without deleting history.",
            "The app identifies a run of six scheduled/accepted workdays and requires a Supervisor-only, one-time exception before offering another shift. Attendance is not independently verified by the app.",
            "Electrician eligibility checks scheduled shifts and accepted coverage against a 12-hour work cap and 10-hour rest requirement. Coverage offers use fixed eight-hour slots.",
            "Work-limit calculations rely on schedule and accepted-coverage records, not clocked attendance. They are not an independent legal determination.",
        ),
    ),
    (
        "Reports, email, and notifications",
        "IMPLEMENTED",
        (
            "Admins and Supervisors can view coverage on demand and download a CSV report for the selected dates and permitted crafts. Overtime Report shows balances and offer outcomes. Who Is Off provides the printable calendar PDF.",
            "The Supervisor configures the shared coverage email address and report time zone in Coverage configuration. Notification emails go to the recipient employee's saved email address, using the shared address as Reply-To.",
            "In-app notifications cover offers, decisions, and cancellations. The worker emails coverage notifications when SMTP is configured, except where the employee chose Text only. In-app offers remain available for the employee to answer.",
        ),
    ),
)


USER_DIRECTIONS_SECTIONS = (
    (
        "Start here: three different actions",
        "IMPLEMENTED",
        (
            "Availability says who is willing to work. It does not create an open job.",
            "Find coverage on a report-off creates an opening. It does not send an offer.",
            "Send overtime offer asks a selected employee to work. The job is filled only after they accept.",
        ),
    ),
    (
        "Employee: report time off",
        "IMPLEMENTED",
        (
            "Open User Panel > Report off work.",
            "Choose the reason and the date or dates. For a vacation week, use the vacation-week option.",
            "Your request will be reported. Management will review and determine any applicable pay outside the app.",
            "Check the details and select Submit report-off request. Check My days off below.",
            "The Supervisor handles coverage separately. You do not need a replacement to make your report visible on Who Is Off.",
        ),
    ),
    (
        "Employee: say when you can work overtime",
        "IMPLEMENTED",
        (
            "Open User Panel > Set days I am available to work.",
            "Choose Just this week or Every week, then select your available days and shifts.",
            "For every day and shift, turn on Send me all overtime that comes available instead.",
            "Choose a contact method and select Submit. Check My current availability below. Email delivery requires the site's email service to be configured; you can always check offers in the app.",
            "To change availability, adjust it and select Submit again. Choosing I am never available for overtime clears it immediately.",
        ),
    ),
    (
        "Employee: answer an overtime offer",
        "IMPLEMENTED",
        (
            "Open User Panel > Available overtime.",
            "Read the date, shift, craft, and job details. Extra staffing shows the special-work request rather than an absent employee's job.",
            "Select Accept offer if you can work, or Decline if you cannot. Acceptance fills the opening; no further Admin approval is needed.",
        ),
    ),
    (
        "Supervisor: handle call-offs",
        "IMPLEMENTED",
        (
            "Open Admin Panel > Operations > Employee availability & report-offs.",
            "Set Request dates from / to. These are the dates of the requests, not the dates they were submitted.",
            "Under Call-offs & time off - coverage needed, open a day and read each report.",
            "Select Find coverage to create the scheduled opening. A scheduled day off is recorded without creating an opening.",
            "Next, use Find Coverage to send offers. If a submission is a duplicate or error, use Dismiss duplicate/error, enter a reason, and confirm. Do not use dismissal to tell an employee to attend work.",
        ),
    ),
    (
        "Supervisor: acknowledge availability",
        "IMPLEMENTED",
        (
            "On Employee availability & report-offs, go to Overtime availability - willing to work. Availability already works for offers.",
            "Open a day and select Mark as reviewed for one submission, or use Mark all availability as reviewed for the selected dates.",
            "For new submissions to be acknowledged automatically, turn on Automatically mark new availability as reviewed and select Save automatic review. Turn it off and save to stop automatic review.",
            "Automatic review applies to new availability for all crafts. It does not process existing pending submissions or report-offs. Check Reviewed Requests for completed reviews.",
        ),
    ),
    (
        "Admin or Supervisor: create an opening",
        "IMPLEMENTED",
        (
            "Open Admin Panel > Operations > Find Coverage. Admins work within assigned crafts; Supervisors can work across all crafts.",
            "To cover an absence, open Make a request to cover a job. Select the employee, reason, and dates, then submit the form.",
            "For special work instead of an absence, open Bring in an Extra Employee. Enter who requested it, why, the craft, date, and shift. Select Request extra employee.",
            "Creating an opening does not send an offer. Continue to Send overtime offers - action required below.",
        ),
    ),
    (
        "Admin or Supervisor: send offers and track coverage",
        "IMPLEMENTED",
        (
            "In Find Coverage, set the dates in Send overtime offers - action required. The same dates apply to open jobs, waiting responses, filled jobs, and the CSV report.",
            "Under Open jobs - send overtime offers, open a day. Choose an eligible employee and select Send overtime offer.",
            "If No eligible employees appears, read the explanation. Check saved availability, craft, work schedules, and conflicts. A required workday exception must be handled by a Supervisor.",
            "Check Awaiting responses for sent offers. An unanswered offer is not filled coverage.",
            "Check Filled jobs after an employee accepts. The accepted employee is the replacement for that opening.",
        ),
    ),
    (
        "Admin or Supervisor: cancel or reopen coverage",
        "IMPLEMENTED",
        (
            "If absence coverage is no longer needed, open Cancel an OT request in Find Coverage. Check the employee and dates, then select Cancel absence and coverage. This cancels that absence's coverage jobs and notifies affected employees; it keeps the history.",
            "If only the accepted replacement cannot work, use the reopen action on the job in Filled jobs instead of cancelling the whole absence. Record a no-show only when appropriate. Accepted hours remain in the balance.",
            "After reopening a job, return to Open jobs - send overtime offers and send another offer.",
        ),
    ),
    (
        "Admin or Supervisor: calendars, reports, and employee details",
        "IMPLEMENTED",
        (
            "Open Who Is Off to choose crafts and a month. Select a day for details. Use Save calendar PDF to save a printable copy.",
            "To email a saved calendar, attach the PDF in your email application. If a PDF opens in a browser preview, return to the portal tab or use Back.",
            "Use Download coverage report (CSV) in Find Coverage for the selected dates. Use Overtime Report to view balances and offer outcomes.",
            "Use Job Symbols to search and update permitted employee assignments. Employees can update their own name, contact details, job symbol, and shift on their employee card.",
            "Only a Supervisor can add or delete employees. Deletion requires confirmation and may be blocked by coverage or history records.",
        ),
    ),
)


BUTTON_WORKFLOW_SECTIONS = (
    (
        "1. User - signing in and account buttons",
        "IMPLEMENTED",
        (
            "Who uses this section: every employee, including Admins and Supervisors. The sections below add controls for each higher role; they do not replace the User controls.",
            "Sign in: enter your employee number and password to open your account.",
            "Create Account: open account registration. Continue checks your employee number; complete the requested details and use Create Account to finish.",
            "Forgot password?: open password recovery and use Continue after entering your employee number. Follow the on-screen recovery instructions. Back to sign in returns to the login form.",
            "Change password opens the password form. Update password saves the new password after the required checks.",
            "Log out: end your signed-in session, especially on a shared device.",
            "Workflow: sign in, select User Panel, and choose the action you need. Use Job Symbols for your employee card. Log out when finished.",
        ),
    ),
    (
        "1. User - Report off work",
        "IMPLEMENTED",
        (
            "Report off work: open this User Panel action to report an absence. I would like to take a selects the requested leave type; the calendar selects the day or vacation-week range. Notes adds a short explanation.",
            "Submit report-off request: record the selected absence. Management reviews the requested leave type and determines any applicable pay outside the app. Submission does not guarantee paid leave.",
            "My days off: read your reported dates and processing status below the form.",
            "Modify request: expand a pending single-day request to edit it. Save changes records the edits. Processed requests no longer have these pending-request controls.",
            "Confirm cancellation and Cancel request: remove a pending report. For a vacation week, cancel the week and submit a replacement rather than editing individual days.",
            "Workflow: choose the leave type, check the dates, read the pay notice, and submit. Check My days off. Coverage is handled separately; submitting does not assign a replacement.",
        ),
    ),
    (
        "1. User - Set days I am available to work",
        "IMPLEMENTED",
        (
            "Set days I am available to work: open the availability editor. Availability frequency chooses Just this week or Every week. Select each day and shift you could work; leave unavailable shifts unselected.",
            "Send me all overtime that comes available: select every day and shift, every week. Submit is still required to save. This does not accept work or guarantee that every opening will be offered to you.",
            "I am never available for overtime.: clear saved availability immediately. This choice does not wait for Submit.",
            "How would you like to be contacted?: choose Email, Text, or Both. Email requires the site's email service; text messaging is not set up. Check the app for offers regardless of contact choice.",
            "Submit: save the selected availability and contact preference. Use it again after changing your days or shifts.",
            "My current availability: check the saved summary after submitting.",
            "Workflow: select frequency, days and shifts, choose a contact method, and submit. Availability makes you a possible candidate; it does not create an opening or send an offer.",
        ),
    ),
    (
        "1. User - Available overtime and notifications",
        "IMPLEMENTED",
        (
            "Available overtime: open offers, claimed overtime, and your overtime history. Claim an overtime spot lists shifts actually offered to you, not every open job.",
            "Accept offer: agree to work the displayed shift and fill that opening. Read the date and shift first.",
            "Decline: turn down that offer. Declined hours count in the overtime balance.",
            "Cancel my acceptance: withdraw from a future accepted offer under Overtime you claimed. The job needs coverage again and the Admin is notified. Accepted hours remain in your balance.",
            "Mark as read: clear a notification from the unread list. It does not accept, decline, or cancel an offer.",
            "Overtime history and balances: expand to see your accepted and declined offers, your balance, and balances for your craft. This is a display, not a payroll approval.",
            "Workflow: read the offer, accept or decline, then check Overtime you claimed. If you later cannot work, cancel your acceptance rather than assuming a read notification changes the assignment.",
        ),
    ),
    (
        "1. User - Job Symbols and your employee card",
        "IMPLEMENTED",
        (
            "Job Symbols: Users see their own employee card. Admins and Supervisors can open My employee card for the same personal controls.",
            "Save my information: save your name, phone, email, job symbol, and shift. The job symbol determines craft and days off. Your employee number is not editable here.",
            "Workflow: check your contact details and current assignment, correct them if needed, and save. Contact a Supervisor for an employee-number change.",
        ),
    ),
    (
        "2. Admin - navigation and starting coverage",
        "IMPLEMENTED",
        (
            "Access: Admins also have the User controls above. Admin Panel > Operations contains Find Coverage, Who Is Off, and Overtime Report. The employee-review page, People & Access, and System are Supervisor-only in the current navigation.",
            "Craft scope: normally coverage is limited to assigned crafts. An Admin assigned to Foremen can handle coverage, calendars, and overtime reports for all crafts. Employee configuration still uses the Admin's assigned crafts.",
            "Find Coverage: open coverage management. It is also available as a User Panel action for Admins and Supervisors. If it is already open in Admin Panel, use it there.",
            "Start coverage: on a Call-offs waiting for you card, create coverage for an existing report-off. It creates scheduled openings, not offers. A scheduled day off needs no opening.",
            "Make a request to cover a job: expand to enter an absence received by phone or otherwise not already started. Select the employee, reason, and day or date range.",
            "Send Coverage Request: create openings for that employee's scheduled workdays. Despite the label, this does not send an overtime offer.",
            "Bring in an Extra Employee: expand to request extra staffing, not a replacement for an absent employee. Enter the requester, reason, craft, date, and shift.",
            "Request extra employee: create one extra-staffing opening. It does not repeat, cover a job symbol, or appear on Who Is Off.",
            "Workflow: start coverage from the existing call-off, or create the needed opening. Then continue to Send overtime offers - action required. Do not stop after creating the opening.",
        ),
    ),
    (
        "2. Admin - sending offers and tracking answers",
        "IMPLEMENTED",
        (
            "Send overtime offers - action required: expand the shared coverage workspace. Show coverage jobs from / to sets the date range for all three job lists and the coverage CSV.",
            "Open jobs - send overtime offers: open a day to see jobs without pending offers. Craft counts show how many openings still need offers.",
            "Who to offer this job to (fewest overtime hours first): choose from eligible candidates, ranked by counted overtime hours and then employee number. No eligible employees means the current checks leave no additional candidates; review availability, schedules, and conflicts.",
            "Send overtime offer: ask the selected employee to work. This sends an in-app offer; configured email may also notify them. It does not fill the job.",
            "Awaiting responses: expand to track jobs with pending offers. Filled jobs: expand to see accepted assignments. Both use the shared date range.",
            "Emergency broadcast to all eligible candidates: available only when enabled by a Supervisor. First check I understand this notifies every eligible candidate. It sends offers to eligible candidates, not an unrestricted waiver of work rules.",
            "Download coverage report (CSV): save the displayed date range's coverage details for use outside the app.",
            "Workflow: select dates, open a job, choose a candidate, and send the offer. Monitor Awaiting responses. Confirm acceptance in Filled jobs; an unanswered offer is not coverage.",
        ),
    ),
    (
        "2. Admin - cancellation, reopening, and no-shows",
        "IMPLEMENTED",
        (
            "Cancel an OT request: expand the list of active absence-coverage requests. Check the employee and dates carefully.",
            "Cancel absence and coverage: cancel that absence and its coverage jobs, notifying affected employees. History is kept and accepted hours stay counted. This is not a permanent-delete button.",
            "Reopen coverage: on a Filled jobs card, remove the accepted replacement so the job can be offered again without cancelling the absence. Accepted hours remain counted.",
            "Mark no-show: record that the accepted replacement did not attend and reopen the job. Do not use this merely because someone declined an offer. Accepted hours remain counted.",
            "Workflow: cancel the whole absence only when its coverage is no longer needed. If just the replacement changes, reopen the job instead, then send another offer from Open jobs - send overtime offers.",
        ),
    ),
    (
        "2. Admin - Who Is Off and Overtime Report",
        "IMPLEMENTED",
        (
            "Who Is Off: open the absence calendar. Month chooses the displayed month. Crafts selects which permitted crafts appear; All crafts selects every craft available to your account.",
            "Day buttons: select a calendar date to read that day's absence details. A report-off can appear before coverage is filled.",
            "Save calendar PDF: download a printable calendar. Print or attach the saved PDF in your email application; this button does not email it.",
            "Overtime Report: open Overtime balance and outcome report for offer results and balances within your coverage scope.",
            "Download overtime outcomes (CSV): save the recorded accepted/declined outcomes when records exist. Download current overtime balances (CSV): save the balance summary.",
            "Workflow: use Who Is Off to understand absences, Find Coverage to fill openings, and Overtime Report to check counted hours. A calendar entry is not proof of assigned coverage.",
        ),
    ),
    (
        "2. Admin - employee configuration in Job Symbols",
        "IMPLEMENTED",
        (
            "Search employees: type a name, username, employee number, job symbol, or craft. Select the matching row; narrow a long result list before selecting.",
            "Save employee configuration: save the selected employee's name, job-symbol prefix and code, days off, contact details, and notes. Admins cannot change employee numbers, and changes must stay within their assigned crafts.",
            "Split shift: enable different shifts on selected working weekdays. Regular shift sets the base shift; Days with a different shift selects overrides. Days off still come from the job symbol.",
            "Save work shift schedule: save the regular shift and any weekday overrides. Turning Split shift off and saving removes those overrides.",
            "Workflow: find the employee, save configuration changes, then save schedule changes separately if needed. Accurate craft, days off, and shifts affect coverage eligibility.",
        ),
    ),
    (
        "3. Supervisor - navigation and processing call-offs",
        "IMPLEMENTED",
        (
            "Access: Supervisors have the User and Admin controls above across all crafts, plus the controls below. Area selects Operations, People & Access, or System; Task selects a page within that area.",
            "Employee availability & report-offs: open this Operations task. Request dates from / to filters pending items and reviewed history by the requested dates, not the dates submitted.",
            "Call-offs & time off - coverage needed: open a day, then a craft group if shown, to read individual absence reports.",
            "Find coverage: on a report-off, record it and create or reuse the scheduled coverage openings. A day off is recorded without creating an opening. It does not send offers.",
            "Dismiss duplicate/error: reveal the dismissal controls only for a mistaken or duplicate submission. Enter Reason for dismissal, check Confirm this is a duplicate or error, and select Confirm dismissal.",
            "Confirm dismissal: save the reason and remove the item from the pending list. Do not use dismissal to deny permission to be absent. Linked active coverage must be resolved through Find Coverage first.",
            "Reviewed Requests: expand to inspect recorded, reviewed, and dismissed submissions, including who reviewed them and whether availability review was automatic.",
            "Workflow: review call-offs by date, use Find coverage for genuine reports, then go to Find Coverage and send offers. These processing actions do not approve leave balances or payroll coding.",
        ),
    ),
    (
        "3. Supervisor - reviewing overtime availability",
        "IMPLEMENTED",
        (
            "Overtime availability - willing to work: read saved availability separately from call-offs. Availability is already usable for offers before acknowledgement.",
            "Mark as reviewed: acknowledge one availability submission. It does not create a job, send an offer, or assign work.",
            "Mark all availability as reviewed: acknowledge pending availability within the selected request dates. The number on the button is the pending count. Call-offs are unchanged.",
            "Automatically mark new availability as reviewed: choose whether future availability submissions should be acknowledged automatically for all crafts.",
            "Save automatic review: persist that setting. It works while the page is closed, but does not process existing pending submissions or report-offs. Turn the setting off and save to stop it.",
            "Workflow: acknowledge existing availability individually or in bulk. Optionally save automatic review for new submissions. Use Find Coverage separately when an actual job needs an offer.",
        ),
    ),
    (
        "3. Supervisor - workday exceptions and balance resets",
        "IMPLEMENTED",
        (
            "Approve one-time six-day exception: in Find Coverage, approve the selected candidate's exception for that specific opening when the six-consecutive-day warning appears. This is not blanket approval or an offer.",
            "Workflow for an exception: review the warning and employee, approve only if appropriate, then use Send overtime offer. The employee must still accept.",
            "Confirm reset of all coverage overtime balances: confirm the app-wide reset in Overtime Report. Reset note can explain why.",
            "Reset overtime balances: start current counted balances over from the reset point. This affects all crafts, not just a displayed employee. Lifetime records and offer history remain.",
            "Workflow for a reset: check the current balances, enter a note if needed, confirm, then reset. Do not use this to fix an individual offer or approve payroll.",
        ),
    ),
    (
        "3. Supervisor - People & Access",
        "IMPLEMENTED",
        (
            "Create Admin: open this task, select a craft and an active employee with an account, then use the Create Admin button to grant the Admin role and assign that craft.",
            "Remove Admin from craft: remove the selected craft assignment. It does not change the account's Admin role; use Set User Permissions if the role must also change.",
            "Set User Permissions: choose an account and a Permission level. Save permissions applies the selected User, Admin, or Supervisor role. A role change alone is not the same as assigning an Admin to a craft.",
            "Account permission level: in a selected employee's Job Symbols record, choose New permission level and confirm the named change. Save permission level applies it. Protected accounts and your own account cannot be changed through this control.",
            "Workflow: make sure the employee has an account, assign the intended role, and assign crafts for an Admin. When removing access, check both role and craft assignments. The protected Supervisor and last-Supervisor safeguards apply.",
        ),
    ),
    (
        "3. Supervisor - adding and removing employee records",
        "IMPLEMENTED",
        (
            "Add new employee: expand this section on Job Symbols, complete the employee details, and select Add Employee. An employee record is separate from the employee creating a sign-in account.",
            "Save employee configuration: Supervisors can also change an employee number and manage employees across crafts. Check identity and assignment before saving.",
            "Delete employee: expand, select the employee, and read the deletion checks. Confirm the named permanent deletion before using Permanently delete employee.",
            "Permanently delete employee: remove an eligible employee record, login, and requests. Protected accounts and records with blocking coverage/history cannot be deleted. This is different from cancelling a request.",
            "Job Symbols in use: select unused symbol rows. After Are you sure? This is permanent., use Delete selected job symbol(s); the button includes the selected count. Symbols assigned to employees are kept.",
            "Workflow: add an employee and check the assignment, then have them create their account. Remove records or unused symbols only after checking the displayed safeguards; deletion is permanent.",
        ),
    ),
    (
        "3. Supervisor - System settings and reference documents",
        "IMPLEMENTED",
        (
            "Coverage configuration: open the site-wide notification and fallback settings. Shared coverage inbox is the email reply-to; Report time zone controls time-zone-dependent automatic offers.",
            "Allow manual emergency offers: make the emergency broadcast action available in Find Coverage. It does not send an offer by itself.",
            "Enable automatic fallback: let the worker offer an opening to a ranked eligible candidate after Admin response timeout (minutes). A decline advances fallback when applicable. Set a report time zone for same-day automatic offers.",
            "Save coverage settings: persist the shared inbox, time zone, emergency option, fallback option, and timeout. These are separate from automatic availability review.",
            "Rules reference: choose Overtime Portal Rules, User Directions, or Buttons & Workflows by Role using Document. Each describes the current app, not proposed features.",
            "Download Overtime Portal Rules (PDF), Download User Directions (PDF), and Download Buttons & Workflows by Role (PDF): save the selected guide. Print inside the document opens printing. These buttons do not send documents or offers to employees.",
            "Workflow: change only the needed setting, save it, then use the relevant Operations page. Use these reference documents to train each role; saved PDFs can be shared outside the app.",
        ),
    ),
)


def build_rules_html():
    return _build_reference_html("Overtime Portal Rules", RULES_SECTIONS)


def build_user_directions_html():
    return _build_reference_html("User Directions", USER_DIRECTIONS_SECTIONS, numbered=True)


def build_button_workflows_html():
    return _build_reference_html("Buttons & Workflows by Role", BUTTON_WORKFLOW_SECTIONS)


def _build_reference_html(document_title, document_sections, *, numbered=False):
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    list_tag = "ol" if numbered else "ul"
    sections = "".join(
        f"<h2>{escape(title)}</h2>"
        f"<{list_tag}>{''.join(f'<li>{escape(rule)}</li>' for rule in rules)}</{list_tag}>"
        for title, _, rules in document_sections
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{escape(document_title)}</title>
<style>
html {{ background: #ffffff; color-scheme: light; }}
body {{ font-family: Arial, Helvetica, sans-serif; color: #1e293b; background: #ffffff; margin: 0; padding: 12px 18px; font-size: 14px; line-height: 1.45; }}
h1 {{ text-align: center; font-size: 22px; margin: 4px 0; }}
.sub {{ text-align: center; color: #475569; font-size: 12px; margin-bottom: 12px; }}
.warn {{ background: #fff7ed; border: 1px solid #fdba74; color: #7c2d12; padding: 8px 10px; border-radius: 4px; font-size: 13px; }}
h2 {{ color: #123b5d; font-size: 17px; margin: 18px 0 2px; break-after: avoid; }}
.status {{ color: #475569; font-weight: bold; font-size: 11px; margin-bottom: 4px; break-after: avoid; }}
li {{ margin-bottom: 5px; break-inside: avoid; }}
button {{ background: #123b5d; color: #fff; border: 0; padding: 8px 16px; border-radius: 4px; cursor: pointer; font-size: 14px; }}
.bar {{ text-align: right; }}
@media print {{ .bar {{ display: none; }} body {{ padding: 0; }} }}
</style></head><body>
<div class="bar"><button onclick="window.print()">Print</button></div>
<h1>{escape(document_title)}</h1>
<div class="sub">Current application workflow reference | Generated {generated_at}</div>
<div class="warn"><b>Scope:</b> This reference describes implemented application behavior and the current workflow. Proposed features and future policy decisions are excluded. Email delivery requires configured SMTP.</div>
{sections}
</body></html>"""


def build_rules_pdf():
    return _build_reference_pdf("Overtime Portal Rules", RULES_SECTIONS)


def build_button_workflows_pdf():
    return _build_reference_pdf("Buttons & Workflows by Role", BUTTON_WORKFLOW_SECTIONS)


def build_user_directions_pdf():
    return _build_reference_pdf("User Directions", USER_DIRECTIONS_SECTIONS, numbered=True)


def _build_reference_pdf(document_title, document_sections, *, numbered=False):
    buffer = BytesIO()
    styles = getSampleStyleSheet()
    styles.add(
        ParagraphStyle(
            name="RulesTitle",
            parent=styles["Title"],
            alignment=TA_CENTER,
            fontName="Helvetica-Bold",
            fontSize=20,
            leading=24,
            spaceAfter=8,
        )
    )
    styles.add(
        ParagraphStyle(
            name="RulesSubtitle",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            textColor=colors.HexColor("#475569"),
            fontSize=9,
            leading=12,
            spaceAfter=14,
        )
    )
    styles.add(
        ParagraphStyle(
            name="RulesSection",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=16,
            textColor=colors.HexColor("#123B5D"),
            spaceBefore=12,
            spaceAfter=5,
            keepWithNext=True,
        )
    )
    styles.add(
        ParagraphStyle(
            name="RulesStatus",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=colors.HexColor("#475569"),
            spaceAfter=4,
            keepWithNext=True,
        )
    )
    styles.add(
        ParagraphStyle(
            name="RulesBullet",
            parent=styles["BodyText"],
            fontSize=9,
            leading=12,
            leftIndent=12,
            firstLineIndent=-8,
            spaceAfter=4,
        )
    )
    styles.add(
        ParagraphStyle(
            name="RulesWarning",
            parent=styles["BodyText"],
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#7C2D12"),
        )
    )

    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        rightMargin=0.68 * inch,
        leftMargin=0.68 * inch,
        topMargin=0.62 * inch,
        bottomMargin=0.62 * inch,
        title=document_title,
        author="Overtime Portal",
        subject="Implemented application behavior and current workflow",
    )
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    story = [
        Paragraph(escape(document_title), styles["RulesTitle"]),
        Paragraph(
            f"Current application workflow reference | Generated {generated_at}",
            styles["RulesSubtitle"],
        ),
    ]
    warning = Table(
        [
            [
                Paragraph(
                    "<b>Scope:</b> This reference describes implemented application "
                    "behavior and the current workflow. Proposed features and future "
                    "policy decisions are excluded. Email delivery requires configured SMTP.",
                    styles["RulesWarning"],
                )
            ]
        ],
        colWidths=[7.12 * inch],
    )
    warning.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFF7ED")),
                ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#FDBA74")),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.extend([warning, Spacer(1, 10)])

    for title, _, rules in document_sections:
        story.append(Paragraph(escape(title), styles["RulesSection"]))
        list_items = [
            ListItem(
                Paragraph(escape(rule), styles["RulesBullet"]),
                leftIndent=10,
            )
            for rule in rules
        ]
        story.append(
            ListFlowable(
                list_items,
                bulletType="1" if numbered else "bullet",
                start="1" if numbered else "square",
                leftIndent=12,
                bulletFontName="Helvetica",
                bulletFontSize=6,
                bulletColor=colors.HexColor("#123B5D"),
            )
        )

    def draw_footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#64748B"))
        canvas.drawString(0.68 * inch, 0.35 * inch, document_title)
        canvas.drawRightString(
            letter[0] - 0.68 * inch,
            0.35 * inch,
            f"Page {document.page}",
        )
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()
