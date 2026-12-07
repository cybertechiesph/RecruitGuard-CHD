# RecruitGuard-CHD

RecruitGuard-CHD is a secure-by-design Django recruitment management prototype for DOH-CHD CALABARZON. The repository currently implements one shared platform, one shared database, and one shared workflow engine for two recruitment branches: Plantilla and COS.

The project is split into two portals:

- Applicant Portal at `/apply/`
- Internal Portal at `/internal/`

## Current project status

The repository is already beyond a starter scaffold. The current codebase includes models, forms, views, templates, services, migrations, admin registrations, and automated tests for the thesis-aligned recruitment workflow.

Implemented now:

- Internal identity and access control for the locked actor set: Applicant, Secretariat, HRM Chief, HRMPSB Member, Appointing Authority, and System Administrator
- Protected internal login, logout, password change, and internal account management
- Controlled Position Reference catalog management plus recruitment entry management for Plantilla and COS
- Public applicant intake with required document uploads, OTP verification, receipt generation, and status lookup
- Branch-aware workflow handling for Plantilla and COS
- Level-aware routing with `Level 1 -> Secretariat` and `Level 2 -> HRM Chief`
- Secretariat restriction for Level 2 applications, with controlled and audit-logged override support
- Screening, structured technical/practical examination records with optional evidence uploads, interview scheduling, direct ratings, fallback interview uploads, deliberation, and decision-support handling
- Comparative Assessment Report generation for Plantilla, including entry-scoped versioning
- Final decision recording, completion tracking, controlled reopen, and application closure
- Notification logging and email dispatch for submission acknowledgment, selected, non-selected, checklist, and reminder notices
- Evidence Vault storage with SHA-256 integrity digests, AES-256-GCM encrypted payload storage, archive toggling, and controlled download
- Recruitment audit logging, routing history, protected-record access logging, and controlled export bundle generation

Current repository boundaries:

- Recruitment handling only
- Full onboarding, offboarding, payroll, termination, and full employee lifecycle functions are out of scope
- PostgreSQL is supported through environment variables, but SQLite is currently used automatically for local bootstrap if PostgreSQL settings are left blank
- OTP and notification email flows require valid SMTP credentials in `.env`

The automated test suite currently includes 202 Django tests covering identity, intake, routing, workflow, evaluation, evidence, notification, completion, decision, audit, export, and security-hardening paths.

## Locked stack

- Python 3
- Django
- Django Templates
- Bootstrap
- PostgreSQL
- Gmail SMTP for OTP and email notifications
- `hashlib` for SHA-256
- `cryptography` for AES-256-GCM
- ReportLab
- Python `zipfile`
- Tesseract OCR (a program on the server, not a Python package) for the PDS / Work Experience
  Sheet form check and the name check on uploaded documents

## First-time setup

Needs Python 3.11 or newer (Pillow 13 requires it; tested on 3.12).

The form check (docs/form-check-plan.md) reads scans and photos of the PDS and the Work
Experience Sheet with Tesseract OCR. Install it once (`winget install UB-Mannheim.TesseractOCR`
on Windows, `sudo apt-get install tesseract-ocr` on Ubuntu), then run
`python manage.py form_check` to see whether the portal finds it. Without it, typed PDFs are
still checked; pictures are accepted and marked "not checked" for the reviewer, and
`python manage.py check --deploy` warns (`recruitment.W001`).

The same reader is used by the name check (docs/form-check-plan.md, Round 11): the portal looks
for the applicant's own name on every uploaded document. It never refuses a file. Before Submit
it asks the applicant once about the documents it could not read the name on, and the reviewer
sees the answer beside each file.

### Windows PowerShell

```powershell
git clone https://github.com/strongestleugim/RecruitGuard-CHD.git
cd RecruitGuard-CHD
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools
pip install -r requirements.txt
pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Edit `.env` before continuing.

Minimum values to review in `.env`:

- `DJANGO_SECRET_KEY`
- `APPLICATION_OTP_HASH_SECRET`
- `EVIDENCE_ENCRYPTION_SECRET`
- `EMAIL_HOST_USER`
- `EMAIL_HOST_PASSWORD`
- `DEFAULT_FROM_EMAIL`

Optional local-development database behavior:

- Leave `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` blank to use SQLite locally
- Set `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, and `POSTGRES_PORT` to use PostgreSQL

Continue with database setup and the first internal admin account:

```powershell
python manage.py migrate
python manage.py createsuperuser --username admin --email admin@example.com
python manage.py shell -c "from django.contrib.auth import get_user_model; User = get_user_model(); user = User.objects.get(username='admin'); user.role = User.Role.SYSTEM_ADMIN; user.save()"
python manage.py check
python manage.py test recruitment
python manage.py runserver
```

### macOS / Linux

```bash
git clone https://github.com/strongestleugim/RecruitGuard-CHD.git
cd RecruitGuard-CHD
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools
pip install -r requirements.txt
pip install -r requirements-dev.txt
cp .env.example .env
```

Edit `.env` before continuing, then run:

```bash
python manage.py migrate
python manage.py createsuperuser --username admin --email admin@example.com
python manage.py shell -c "from django.contrib.auth import get_user_model; User = get_user_model(); user = User.objects.get(username='admin'); user.role = User.Role.SYSTEM_ADMIN; user.save()"
python manage.py check
python manage.py test recruitment
python manage.py runserver
```

## Security checks

Development security checks are installed through `requirements-dev.txt`.

```powershell
python manage.py check --deploy
python -m bandit -r config recruitment -x recruitment/migrations,recruitment/tests
python -m pip_audit
```

For production-like deployment checks, set `DJANGO_DEBUG=False` and provide
production secrets and host values before running `python manage.py check --deploy`.
OWASP ZAP and Burp Suite Community should be run only against the approved staging
environment with dummy or synthetic data.

## How to run the server after first-time setup

### Windows PowerShell

```powershell
cd C:\path\to\RecruitGuard-CHD
.\.venv\Scripts\Activate.ps1
python manage.py migrate
python manage.py runserver
```

### macOS / Linux

```bash
cd /path/to/RecruitGuard-CHD
source .venv/bin/activate
python manage.py migrate
python manage.py runserver
```

Open these URLs after the server starts:

- Applicant portal: `http://127.0.0.1:8000/apply/`
- Applicant status lookup: `http://127.0.0.1:8000/apply/status/`
- Internal login: `http://127.0.0.1:8000/internal/login/`
- Internal dashboard: `http://127.0.0.1:8000/internal/`
- Django admin: `http://127.0.0.1:8000/admin/`

## For the System Administrator

The administrator's pages are the six links in the sidebar. The administrator manages staff
accounts and reviews the record; they never open an application, a vacancy or a file's contents.

- **Home**: what needs attention (locked accounts, inactive accounts, failed sign-ins today,
  days since the last audit archive), shortcuts, and the last ten account and security events.
- **Accounts**: search staff by name, username or email; filter by role or status.
  - *Create account*: by default the person is emailed a one-time link to set their own
    password. Choose "Set a temporary password now" only when their email is not working
    yet, and give it to them in person.
  - *An account page* has **Unlock now** (after too many wrong passwords), **Send password
    reset email** (or resend the invitation), **Deactivate** / **Reactivate**, and that
    person's recent activity. An administrator cannot deactivate or demote their own account.
  - *Change permissions* (on the account page): take away work the role usually does, or give
    the few extras allowed (Office Policy to a Secretariat account, the audit log to an HRM
    Chief account). A reason is required, nobody changes their own, and a role change clears
    them. The full list is docs/permissions-for-it-review.md.
- **Audit Log**: everything the system recorded, newest first, grouped by day. Routine
  sign-ins are hidden unless you ask for them. Click an application number to see that application's whole
  history. Export CSV and the printable report follow the filters on screen.
- **Secured Files**: every file saved to an application, with its SHA-256 fingerprint, uploader and
  version. Contents stay with the workflow team.
- **Position References**: the official positions vacancies are created from. Add or edit
  them here; nothing is deleted — untick *Active* to retire one, and existing vacancies keep it.
  The Secretariat and the HRM Chief keep this list too.
- **Maintenance**: failed emails in the last 7 days, the audit trail exported for a date
  range, and audit archives (entries older than six months move to an encrypted file).

## Scheduled jobs

Run these once a day on the server (for example from cron). All are safe to re-run.

```bash
python manage.py emit_deadline_notifications   # in-app alerts for postings closing within 24 hours
python manage.py send_draft_reminders          # one email to applicants whose verified application is still unsubmitted 3 days before closing
python manage.py send_resubmission_reminders   # one email per pending document resubmission, 2 days before its deadline
python manage.py purge_abandoned_drafts        # removes uploaded files of never-submitted drafts 30 days after the vacancy closed (records and audit trail kept)
python manage.py erase_expired_applicant_data  # erases the personal details and files of applications closed more than RECORD_RETENTION_YEARS (3) years ago; a short record without the name is kept
```

Add `--dry-run` to any of them to see what it would do without sending or removing anything.
Erasing cannot be undone, so run `erase_expired_applicant_data --dry-run` first; add
`--as-of 2029-12-31` to the preview to see what a future date would erase. Each run that
erases something writes one "Old Records Cleaned Up" entry with the counts to the audit log,
and each erased application gets an "Applicant Details Erased" entry. Example crontab lines (08:00 daily):

```
0 8 * * * cd /path/to/RecruitGuard-CHD && .venv/bin/python manage.py send_draft_reminders
5 8 * * * cd /path/to/RecruitGuard-CHD && .venv/bin/python manage.py send_resubmission_reminders
10 8 * * * cd /path/to/RecruitGuard-CHD && .venv/bin/python manage.py purge_abandoned_drafts
15 8 * * * cd /path/to/RecruitGuard-CHD && .venv/bin/python manage.py erase_expired_applicant_data
```

## Behind nginx: client IP addresses

Set `RATE_LIMIT_TRUST_X_FORWARDED_FOR=True` on the server (nginx sits in front of Django).
The app then reads the visitor's address from the **right-hand** end of `X-Forwarded-For`,
which nginx appends and the visitor cannot forge. With it `False` behind nginx, every visitor
looks like `127.0.0.1` and shares one rate-limit budget. Rate limits count per browser, with a
per-IP ceiling of `RATE_LIMIT_SHARED_IP_FACTOR` (default 10) times that, so applicants on the
same mobile network (carrier-grade NAT) don't lock each other out.

## Filipino translation (applicant portal)

The applicant pages are available in English and Filipino. Translations live in
`locale/fil/LC_MESSAGES/django.po`. The compiled `django.mo` is committed, so the server needs
nothing extra. After changing any applicant-facing text:

```bash
python manage.py update_translations          # extracts strings, keeps existing translations, compiles the .mo
python manage.py update_translations --check  # fails if any string still needs a Filipino translation
```

Fill in the empty `msgstr ""` entries in the `.po` file, then run the first command again.

## First internal account note

`createsuperuser` gives you Django admin access, but the internal portal only allows internal roles. That is why the setup commands above also set the account role to `system_admin`.

After logging into `/internal/login/` as that account, create the rest of the staff from **Accounts** (see "For the System Administrator" above).

Internal roles used by the system:

- `applicant`
- `secretariat`
- `hrm_chief`
- `hrmpsb_member`
- `appointing_authority`
- `system_admin`

## Useful entry points

- Public applicant portal: `/apply/`
- Public status lookup: `/apply/status/`
- Internal login: `/internal/login/`
- Workflow queue: `/internal/workflow/queue/`
- Administrator home: `/internal/` (System Administrator only)
- Accounts: `/internal/users/`
- Audit log: `/internal/audit/`
- Secured files: `/internal/evidence/`
- Position references: `/internal/position-references/`
- Maintenance: `/internal/maintenance/`
- Django admin: `/admin/`

## Where the workflow rules live

The business rules are in `recruitment/services/`, one module per stage of the recruitment
workflow. Open the file named after the stage to find its rule:

| Module | What it holds |
|---|---|
| `common.py`, `clock.py` | shared constants and helpers, the workflow row lock, when an event counts as held |
| `workflow_map.py` | the workflow as one table: each branch and level's steps, their stages and who handles them (printed into `docs/workflow-rules.md` by `manage.py print_workflow_map --write`) |
| `access.py` | who may see what: queue, visible positions, closed applications, panel membership |
| `routing.py` | how an application moves: handoffs, batch handoff and recall, auto-advance, workflow sections, the generic action processor |
| `entries.py` | vacancies, office policy, weights, document requirements, vacancy panel |
| `intake.py` | applicant portal identity, drafts, OTP, submission, resubmission upload, withdrawal |
| `screening.py`, `exam.py`, `interview.py`, `car.py` | one module per evaluation step |
| `selection.py`, `cos_selection.py` | Plantilla deliberation and decisions; COS selection rounds and picks |
| `reopen.py`, `completion.py` | reopening and stage-record corrections; completion and closing an application |
| `audit.py`, `evidence_vault.py`, `case_notices.py`, `identity.py` | audit log, vault and exports, in-app notices, staff sign-in support |

Three rules keep the package workable, and `ServicesPackageArchitectureTests` checks them:
modules call each other through the module object (`exam.save_exam_record(...)`, never
`from .exam import save_exam_record`), and every name in `recruitment/services/public_names.txt`
stays importable as `from recruitment.services import <name>`, and a date-time becomes a
calendar date only through `clock.local_day()` or `timezone.localdate()`, never a bare `.date()`
(which gives the UTC date, a day early before 8 a.m. Manila). Email delivery and scheduling
stay in `recruitment/notification_services.py` and `recruitment/schedule_services.py`.

The internal-portal views follow it too, in `recruitment/views/`: `case.py` (the application page
and its actions), `batches.py`, one module per evaluation step (`screening.py`,
`exam.py`, `interview.py`, `car.py`, `selection.py`, `completion.py`), and `lists.py`,
`audit.py`, `evidence.py`, `notifications.py`, `policy.py`, `home.py`. They share helpers from
`views/common.py` only; the applicant portal and identity views stay in `portal_views.py`,
`identity_views.py` and `entry_views.py`.

**One word for readers: "application".** The office asked (December 2026) that nothing people
read say "case". The code still does: the model `RecruitmentCase` is the office's processing
record of one application, and the stored number still begins with `CASE-`
(`reference_number`). Pages, emails, reports, exports and file names print it as
"Application No. 2026-0147" (`reference_label`, `case_number_short`, `AuditLog.application_no`,
`export_name`). Staff lists and notices name the applicant first and the number second
(`blinding.py` decides what a viewer may see). `recruitment/tests/test_crawl.py` fails any page
that shows the word.

**The vacancy's number reads "Vacancy No. COS-2026-001".** The same month the office found
"VAC" as hard to read at first glance as "CASE". The stored number still begins with `VAC-`
(`PositionPosting.job_code`); pages, messages, notices, reports and file names print it without
the prefix (`vacancy_label`, `vacancy_number`). The type stays in the number because Plantilla
(`PLT`) and COS each count from 001, so "2026-001" alone would name two vacancies. An
applicant sees the number only on the vacancy's own page, not on the list of job openings.
Audit entries and notices saved before the change are printed the new way when shown (the
`saved_numbers` filter); the saved text itself, the audit metadata and the audit archive keep
the full value. A number typed the way the pages print it is still found
(`common.vacancy_search_term`). The same crawl test fails any page that shows the prefix.

**The Director decides on the vacancy's CAR, and may select anyone who applied.** The HRMU
gave the rule on 7 December 2026 (Round 17): "the Director can choose anyone who applied for
the vacancy with no exception, but yes with a written reason". It replaces the earlier "top
five / deep selection" rule. The full rule is in `docs/workflow-rules.md`, "Appointing
Authority Selection Rules". Plantilla only; COS is untouched.

- From "Vacancy Batches" the Appointing Authority opens a vacancy straight onto its
  Comparative Assessment Report (`vacancy-batch-decision`,
  `/internal/vacancies/<id>/decision/`), not onto a list of the people in it. The page shows
  the CAR in the office's own layout, the same sheet as the printable copy
  (`recruitment/templates/recruitment/car_sheet.html`). Everyone who applied is listed: the
  ranked candidates, then "Other applicants for this vacancy (not ranked)" with a remark
  saying why each is not ranked.
- Any applicant of the vacancy can be selected, ranked or not
  (`unranked_applicants_open_to_selection` gives the ones who are not ranked). Not
  selectable, because they are no longer applicants: one who withdrew, one closed because
  the vacancy was cancelled, a draft that was never submitted, one already approved, and one
  whose personal details were erased by the retention clean-up.
- A written reason is required whenever the pick is not the board's recommendation, and
  always for an applicant who is not ranked on the CAR. Picking the board's recommendation
  needs none. Decision notes stay required. `FinalSelectionForm` takes `selected_case` (or
  the older `selected_item` for a ranked pick), `selection_reason` and `decision_notes`; the
  form, `record_final_selection` and `FinalSelection.clean()` each check the rule.
- "Deep selection" is gone from every page. The columns `is_deep_selection` and
  `deep_selection_justification` stay for the selections recorded before: a new selection
  always stores `is_deep_selection=False` and keeps its written reason in
  `deep_selection_justification`.
- Taking a selection back returns an appointee who was not ranked to where the application
  stood (`FinalSelection.selected_prior_state`, `routing.case_state_snapshot`,
  `routing.restore_case_state`) and reopens the ranked candidates at the Appointing
  Authority step.
- **At the next server update, run `python manage.py migrate`.** Round 17 adds migration
  `0116_final_selection_any_applicant`: a selection can be saved without a CAR row
  (`selected_item` may be empty), and the `selected_prior_state` column is new.

The tests follow the same layout in `recruitment/tests/`: `base.py` holds the shared setup
(`BaseRecruitmentTestCase` and the helper mixins), and each `test_<area>.py` covers one area
(`test_screening.py`, `test_exam.py`, `test_interview.py`, `test_selection.py`,
`test_architecture.py` for the structure rules, and so on). Run one file or one class by its
label:

```powershell
python manage.py test recruitment.tests.test_exam
python manage.py test recruitment.tests.test_exam.BatchExamTests
```

## Notes for reviewers and first-time users

- If SMTP credentials are missing or invalid, the server will still start, but applicant OTP sending and email notifications will fail when triggered.
- The System Administrator role does not automatically get unrestricted visibility of what is inside an application; the repo intentionally keeps access server-side and workflow-aware.
- Django admin access is restricted to actual Django superusers. Normal internal operations are meant to happen in the internal portal.
