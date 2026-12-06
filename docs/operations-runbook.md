# Operations runbook

For whoever runs the DOH–CHD CALABARZON Recruitment Portal server. One page on purpose: what to
back up, how to restore, where the logs are, and how you hear about errors. The daily jobs are
in the README ("Scheduled jobs").

## What holds the data

| Piece | Where | Why it matters |
|---|---|---|
| Database | PostgreSQL (`POSTGRES_DB`, usually `recruitguard_chd`) | Every application, record and audit entry, **and every uploaded or generated file** (applicant documents, exam and interview evidence, CAR PDFs), stored encrypted inside the database. |
| Secrets | the server's `.env` | `DJANGO_SECRET_KEY`, `EVIDENCE_ENCRYPTION_SECRET`, `INTERNAL_MFA_OTP_HASH_SECRET`, database and email passwords. |

So one database dump holds everything; there is no separate files folder to copy (`media/` is
not used for evidence).

**The evidence key is part of every backup.** The files inside the database are encrypted with
`EVIDENCE_ENCRYPTION_SECRET`. A dump restored without that exact value opens, but none of its
files can be read, and changing the value makes every stored file unreadable. Keep a copy of the
`.env` (or at least that value) somewhere other than the server, sealed, with the office. Never
rotate it.

## Nightly backup

Run as the account that owns the project, from cron, once a night:

```bash
BACKUP_DIR=/var/backups/recruitment/$(date +%F)
mkdir -p "$BACKUP_DIR"
pg_dump --format=custom --no-owner "$POSTGRES_DB" > "$BACKUP_DIR/database.dump"
find /var/backups/recruitment -maxdepth 1 -type d -mtime +30 -exec rm -rf {} +
```

Copy each night's folder off the server (another machine or the office's storage). Keep 30
nightly copies and one per month for a year. The daily `erase_expired_applicant_data` job erases
applicant details three years after an application closes (`RECORD_RETENTION_YEARS`), but the
erased details stay in older backups until those backups are deleted, so keep backups no longer
than the office's records rules allow.

## Restore (and test it every three months)

1. Install the project at the same commit, with the **same** `.env` (same `EVIDENCE_ENCRYPTION_SECRET`).
2. Create an empty database, then: `pg_restore --no-owner --dbname "$POSTGRES_DB" database.dump`
3. `python manage.py migrate` (applies any newer migrations), then start the service.
4. Check: sign in, open a closed application, open one of its files (proves the key matches), export it.

Do the whole restore on a spare machine once a quarter. A backup that has never been restored
is a hope, not a backup.

## Logs

- Set `DJANGO_LOG_FILE=/var/log/recruitment/app.log` in `.env` to keep a log file. It rotates at
  10 MB and keeps 5 old files. Passwords, codes, tokens and cookies are redacted before writing.
- Without it, logs go to the service's console (for example `journalctl -u <service>`).
- A "Workflow conflict on …" warning means two people saved the same step at the same moment;
  the second was told to reload. Frequent ones are worth a look, single ones are normal.

## Finding a rule's history

In November 2026 `recruitment/services.py`, `recruitment/views.py` and `recruitment/tests.py`
were split into the `recruitment/services/`, `recruitment/views/` and `recruitment/tests/`
packages with the code moved unchanged. `git log --follow` does not see across that move; use
`git blame -C -C recruitment/services/<module>.py` (or `views/`, `tests/`) to see who last
changed each line before the split.

## Hearing about errors

Set `DJANGO_ADMINS="Name <email>, Other Name <email>"` in `.env`. Every server error (HTTP 500)
then emails those people, with sensitive values redacted. `SERVER_EMAIL` sets the sender
(defaults to `DEFAULT_FROM_EMAIL`). Without `DJANGO_ADMINS`, errors are only in the log.

## The form check (PDS and Work Experience Sheet)

The portal refuses a wrong file in the Personal Data Sheet and Work Experience Sheet slots
(`docs/form-check-plan.md`). Typed PDFs are read directly. Scans and photos are read by
**Tesseract OCR**, a program on this server; no applicant file is sent anywhere.

- **Is the reader working?** `python manage.py form_check` says so and reads a test picture.
  `python manage.py check --deploy` warns (`recruitment.W001`) when it is missing. Install it
  with `sudo apt-get install tesseract-ocr`. If it is not on PATH, give its full path in
  `FORM_CHECK_TESSERACT_CMD` in `.env`; `off` switches picture reading off.
- **Without the reader**, typed PDFs are still checked. Pictures are accepted and marked
  "Not checked" for the reviewer. Nothing is refused for being a picture.
- **Try a file yourself.** `python manage.py form_check --form pds page1.jpg page2.jpg page3.jpg
  page4.jpg` (or `--form wes file.pdf`) prints what the portal would answer for those files,
  taken together as one document. Use it when an applicant says a good file was refused.
- **The first weeks.** The picture reading was proven on computer-made pictures only, never on
  real phone photos (the team could not get any). So watch it: in the audit log, choose
  *Documents & files* and look for **Upload Refused by the Form Check**. Each entry gives the
  document and the reason. A few "Could not be read" are normal. If many honest applicants are
  stopped by it, the HRM Chief can change Office Policy, "When the system can't read a PDS or
  Work Experience Sheet", to *Accept it and mark it for the reviewer*. Old forms and wrong
  documents are still refused then.
- **Pictures refused as "Not the form".** Pages 2 to 4 of the PDS say what they are only in
  the small print at the foot. A clear photo that cuts that edge off, or hides it under a
  thumb, reads like another document and is refused with "Not the form" (*Kind of file:
  Picture*), whatever the Office Policy choice. The message asks for a photo of the whole
  page. If the log shows many of these, tell applicants to upload the filled-in PDS as one
  PDF, which is read exactly.
- At most 30 refused uploads are logged for one application. The file and its name are never
  kept.

## The name check (every document)

The portal also looks for the applicant's own name on every file they add
(`docs/form-check-plan.md`, Round 11). It uses the same reader and sends nothing anywhere.

- **It never refuses a file.** Before Submit the applicant is shown the documents the name was
  not read on and ticks "I checked these files. They are mine." Without the tick the
  application is not sent.
- **For the reviewer.** At screening each document has a "Name check" line, and the ones to
  open first are named above the list. "Name read" can be trusted. "Not read" proves little:
  handwriting, decorative lettering and unclear photos hide a name that is there. A **typed
  file without the name** is the strong sign.
- **In the audit log**, under *Documents & files*: **Applicant Confirmed the Files Are
  Theirs**, with the documents the tick covered.
- **Without the reader**, typed PDFs are still checked. Pictures are "not checked" and the
  applicant is not asked about them.
- **The first weeks.** Like the form check, it was tried on computer-made pictures only. If
  nearly every applicant is asked about nearly every document, the reader is not coping with
  real photos: tell the developers. Nobody is blocked meanwhile.
- What the reader saw in a draft file is kept encrypted beside that file and deleted with it
  when the application is sent or the draft is purged.

## Before going from demo to real use

- The demo droplet's update script **reseeds the database** (`seed_demo_data --force`) on every
  deploy. Remove that step before real data goes in, or every deploy wipes the office's records.
- Rotate the secrets that were used during the demo **except** `EVIDENCE_ENCRYPTION_SECRET`
  (start the real system with a fresh one before the first real upload, then never change it).
- Turn on the nightly backup and the error emails above, and do one test restore.
