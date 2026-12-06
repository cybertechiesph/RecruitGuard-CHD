# Error-proofing round (December 2026)

## Why this was done

During the turnover the office saw the examination page take a score for a candidate who
had been marked absent. That one was fixed earlier. This round asked the wider question:
**where else does the portal accept something that makes no sense?**

## How the hunt was done

Every stage was opened in a live browser on a throwaway copy of the demo data (never the
office's database) and given input a careful person would not type but a tired one might:
a year typed as 2099 or 1990, dates in the wrong order, a step repeated, a step done out of
order, an account switched off in the middle of the work, and requests sent by hand that
the pages themselves never send.

Most of the portal held. The applicant portal, score ranges, closed and withdrawn
applications, and the Appointing Authority's decision page refused everything that was
tried. Twenty-two faults were found (numbered F1 to F22; there is no F14). All are fixed
in this round. Each has a test in `recruitment/tests/test_error_proofing.py`, named by its
number.

## What was found, and what the portal does now

### The serious ones

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F10 | A candidate who missed the exam and was given another sitting was left behind. The interviews and the Comparative Assessment Report (CAR) of the vacancy could be finalized and sent to the Appointing Authority without them, and the portal allows only one CAR per vacancy. | The CAR of a Plantilla vacancy waits. It cannot be prepared or finalized while an applicant of that vacancy is still at screening or the exam, waiting to take the exam again, or waiting for corrected documents. The message names who is waiting and why, on the application page (in place of the invitation to prepare the CAR) and right after the interviews are finalized. Finalizing the interviews is still allowed. |
| F21 | Editing a position reference (title, level) quietly changed a vacancy that already had applications the next time that vacancy was saved, while its applications kept the old level. | A vacancy that already has applications keeps its title, level and unit. The note on the position reference page now says exactly that. |
| F18 | A vacancy with applications could be set back to Draft by a hand-made request. | Refused: "This vacancy already has applications, so it can't go back to Draft. Suspend or close it instead." |

### Interviews, decision and results

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F8 | Once any rating was saved for a candidate, the office could no longer record that the candidate did not attend: the "Mark absent" button disappeared, and the message said to remove the ratings, which no page could do. | On the vacancy's interview page, "Mark absent" stays, with a tick box "Remove the saved ratings" when ratings exist. Without the tick the absence is refused and the ratings stay. With it, the absence is recorded and the ratings are removed. The audit log keeps who rated and what each rating was. For COS, choosing "Absent" and emptying the score box does the same for a score saved earlier; before, that left a batch that could never be finalized. |
| F9 | The "first deliberation held on" date and "members present" were not checked. A date in 2099 went into the history. | The date must be a real date, not in the future and not before the last interview of the vacancy. Members present must be from 3 to 5. |
| F12 | "Deep selection" could be ticked for a candidate ranked in the top five. | Refused on the page and again on the server: deep selection is only for a candidate ranked outside the top five. |
| F13 | The memo "posted on" date could be years before the decision it announces. | The memo cannot be dated before the day the decision was recorded. |
| F11 | Returning a CAR without a reason said "Field: This field is required." | It says "Reason: Add a short reason before you continue." |

### Dates that can only be a mistyped year

A date more than a year from today (or, for a vacancy's opening and publication, more than
a year ago) is refused with "Check the year: …". Only a date that is new or changed is
checked, so an old record can still be opened and saved.

| No. | Where |
| --- | --- |
| F3 | Exam schedule and interview schedule (every save emails all the candidates), reminder deadline, extended resubmission deadline |
| F16, F17 | Vacancy opening, closing and publication dates. The publication date also can't be after the closing date. |
| F15 | Completion: effective date, announcement date and deadline, and the day a requirement was received. None of these can be before the application was submitted. |
| F1, F4 | Exam validity window: "valid until" can't be before "valid from" (now checked on a draft too), can't be before the exam itself, "valid from" can't be more than a year after the exam, and "valid until" can't be more than 10 years after it. |

### Panel and accounts

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F19 | The standing HRMPSB panel could be saved with one or two members, fewer than a quorum. | Choose at least 3 members, or none. |
| F20 | Switching off an account, or changing its role, gave no warning when it was the only Appointing Authority, the only HRM Chief, the only Secretariat, a standing panel member, or a panel member with ratings in an interview that is not finalized. | The administrator is told what will stop, in the confirmation box before and in a notice after. Switching an account off is never refused, because it can be a security step. Changing the role of a panel member who has ratings in an unfinished interview is refused until that interview is finalized. |
| F22 | Retiring a position reference made every vacancy that used it impossible to edit, suspend or close. | A vacancy keeps the reference it was created with. A retired reference is still refused for a new vacancy, when an existing vacancy is switched to it, and when a draft that was never published is made Active. |
| F6 | A hand-made request to set a vacancy's end-user members silently dropped an account that is not a panel member, and showed a developer message for a word. | Both are refused with a plain message. |
| F7 | The same competency could be on a rating sheet twice. | Refused: the name is already on the rating sheet. |

### Small ones

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F2 | A made-up exam outcome sent by hand was treated as "Completed". | Refused: choose Completed, Absent or Waived. |
| F5 | Updating an applicant's contact details with the same number typed another way (0917… and +63917…) was logged as a change and a notice was sent. | Seen as unchanged; nothing is logged or sent. |

## Decisions taken in this round

These were chosen as the smallest safe rule. The office may want a different one.

1. **The CAR waits for everyone.** Every applicant of a Plantilla vacancy has to reach the
   HRMPSB step, or have their application closed, before the CAR is prepared. If the office
   wants to go ahead without a candidate, it closes that application first (not qualified,
   withdrawn, or absent and not excused).
2. **"A mistyped year" means more than 366 days from today.** A vacancy, exam or deadline
   that is truly more than a year away cannot be typed in.
3. **The memo date** is compared with the day the decision was recorded in the portal, not
   with a date written on paper.
4. **Removing the ratings of a candidate who did not attend** deletes the ratings. The audit
   log entry "Interview Ratings Removed" lists who rated and the scores. A scanned paper
   rating sheet that was uploaded stays in the secured files. For Plantilla it takes a tick;
   for COS, choosing "Absent" and emptying the score box is taken as the same intent
   ("Absent" with the old score still in the box is refused as a slip).
5. **Switching off an account is never refused.**
6. **The standing panel** is none or at least 3 members.
7. A vacancy with applications keeps its **title, level and unit**. The salary grade and
   the Qualification Standards shown with it still follow the position reference as it is
   saved now.

## Questions for the office (nothing was changed for these)

1. An absent candidate can be marked "rescheduled" with no letter of intent on file. Should
   the letter be required?
2. The CAR weights can be saved as ETE 0 / Exam 100 / Interview 0. Should each part have a
   lowest allowed weight?
3. A position reference can be saved as Salary Grade 28 and First Level. Should the level
   follow the salary grade?
4. A staff account can use an email address that an applicant also uses. Should that be
   refused?

## Not covered by the hunt

- The COS deliberation and selection pages beyond their forms, and the HRM Chief's Level 2
  path end to end.
- Exports and the audit log filters.
- Two people pressing the same button at the same instant on PostgreSQL. (The throwaway
  database was SQLite, which cannot show this.)

## How the fixes were checked

- One test per fault, plus the existing tests that described the old behaviour, which were
  rewritten to the new rule (five of them).
- In a live browser on a throwaway database: F8, F9, F10, F12, F16, F17, F18, F19, F20, F21,
  and F1 to F4. The rest (F5, F6, F7, F11, F13, F15, F22) are covered by their tests only.
- The pictures in the User Manual were not retaken. The pages that look different are the
  vacancy's interview page (the tick box beside "Mark absent"), the application page while
  the CAR is waiting, and the "Deactivate account" confirmation.

## For whoever updates a server

This round adds one migration, `0113_error_proofing_audit_action` (it only adds the audit
log label "Interview Ratings Removed"). Run `python manage.py migrate` after updating.
