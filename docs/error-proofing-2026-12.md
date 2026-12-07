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
| F12 | "Deep selection" could be ticked for a candidate ranked in the top five. | Refused on the page and again on the server: deep selection is only for a candidate ranked outside the top five. *Note, 7 December 2026 (Round 17): this rule was replaced. There is no deep selection any more. The current rule is in `docs/workflow-rules.md`, "Appointing Authority Selection Rules".* |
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

## The four questions, and what was decided

The first hunt left four things as questions, because the right answer depends on how the
office works. They were decided on December 7, 2026.

| No. | The question | Decision | What the portal does |
| --- | --- | --- | --- |
| 1 | An absent candidate could be marked "rescheduled" with no letter of intent on file. Should the letter be required? | **Yes, require it.** | "Rescheduled" is refused until the applicant's letter of intent is filed on that absence: "A candidate is given another sitting only on a letter of intent." The absence card says so before the button is pressed. "The application does not proceed" needs no letter. |
| 2 | The CAR weights can be saved as ETE 0 / Exam 100 / Interview 0. Should each part have a lowest allowed weight? | **No. A zero is allowed.** | Unchanged. The three weights must still add up to 100. |
| 3 | A position reference can be saved as Salary Grade 28 and First Level. Should the level follow the salary grade? | **No. Allowed.** | Unchanged. The level is what the office types. |
| 4 | A staff account can use an email address that an applicant also uses. Should that be refused? | **No. Allowed.** | Unchanged, and on purpose: the rule that keeps a staff member out of a vacancy they applied for (below) works by matching that address. Refusing it would push staff to apply with another address, which the portal could not see. An applicant account has no password, so the shared address gives no way into the internal portal. |

The letter rule has its tests in `recruitment/tests/test_error_proofing_second_hunt.py`
(`LetterBeforeReschedulingTests`).

## Not covered by the hunt

(All three were covered afterwards: see "Second hunt" below.)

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

## Follow-up: a staff member's own application

Question 4 above led to a check: could a staff member process their own application? They
could. Access was decided by role only, and an applicant is always a separate account, so
in a trial a Secretariat marked their own application Qualified and gave it an exam score
of 100, a panel member rated their own interview, and an Appointing Authority selected
themselves. Nothing warned at any step.

**The rule now:** a staff account takes no part in a vacancy for which an application was
sent in with that account's own email address.

- It covers the whole vacancy: its applications (their own and the other candidates'), its
  exam, interview, CAR and results pages, and editing the vacancy itself. One application
  alone would not be enough: the CAR and the selection can be reached from another
  candidate's page, and marking a competitor "not qualified" is the same conflict.
- The person sees a page that says why ("You applied for this vacancy"), and each refused
  attempt is written to the audit log as "Own Application Access Refused".
- The vacancy no longer appears in that person's queue, batches or past records.
- The System Administrator's page for the account names the vacancies it is kept out of.
- Other vacancies, and the other staff of the office, are not affected. The person still
  follows their own application from the applicant portal like any other applicant.
- An application's email is proven by an emailed code before the application can be sent,
  so nobody can lock a staff member out by typing that person's address.

**What it cannot do:**

- It compares email addresses only. A staff member who applies with a different, personal
  address is not seen. Matching names would be wrong: two people can share a name.
- Nobody takes over by itself. If the office has only one account in a role and that
  person applied, the office needs a second account in that role for that vacancy.
- The vacancy's title still shows in the Vacancies list, and an older notice in the bell
  may still name it. Opening either leads to the page that says why.

The code is in `recruitment/services/access.py` (the rule) and
`recruitment/own_application_guard.py` (applies it to every internal page that opens an
application or a vacancy). Tests: `recruitment/tests/test_own_application.py`.

## Second hunt: the areas left out the first time

The list under "Not covered by the hunt" above was then covered: the COS pick pages, the
HRM Chief's own path (Level 2, and the second pass of COS Level 1), the exports and the
audit log filters, and two presses at the same instant on PostgreSQL. Twelve more faults
were found, F23 to F34. All are fixed. Each has a test in
`recruitment/tests/test_error_proofing_second_hunt.py`, named by its number.

### The serious ones

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F23 | COS, one batch. A candidate who missed the interview and was given another one was left behind: the HRM Chief's pick went ahead with no warning, the round closed, and that candidate then sat at the deliberation step for good, with no form and no way out. (The COS twin of F10.) | The pick waits. It cannot be saved or finalized while an applicant of the vacancy is still on the way. The page shows "The pick has to wait" with each name and the reason, in place of the form. An open pool is not held back: whoever is not ready joins the next round. |
| F24 | COS Level 1, open pool. One newer applicant still with the Secretariat shut the HRM Chief out of the exam for everyone already with the Chief: the exam page said there were no candidates. | Each office runs the exam for the applications at its own step. The Chief's exam page lists the applications that are with the Chief; the Secretariat's lists its own. |
| F25 | The HRM Chief could reopen an applicant closed at screening after the CAR was final and with the Appointing Authority. After the selection, that applicant stayed active at screening for good. | Refused: "The CAR of this vacancy is already final, and this application is not in it. Ask the Appointing Authority to return the CAR first." After the CAR is returned the reopen works, and the new CAR compares everyone. The same holds for a one-batch COS vacancy once a pick was finalized in its selection round. |
| F26 | Two presses at the same instant (two people, or one double click), seen on PostgreSQL: two people selected for a one-slot round; one candidate recorded as selected twice; an absence decided both ways at once (the record said "rescheduled" while the application was closed and the result email sent); the Appointing Authority's selection and the return of the CAR both accepted; a take-back, a reopen and a withdrawal each done twice, with a second email; an error page in place of a message. | Each of these steps now waits for the other at the vacancy's (or the application's) row lock, then reads the record again and meets the ordinary "already done" message. The pick page also carries what the selection looked like when it was opened; finalizing from a page that is out of date is refused with "The selection of this vacancy changed while this page was open." |

### The others

| No. | What went wrong | What the portal does now |
| --- | --- | --- |
| F27 | The COS pick page opened by its address for any staff role, and named who was selected and the notes on the pick: a panel member, the Appointing Authority, or the Secretariat on a Level 2 vacancy. | It opens for the HRM Chief, and for an office that works or worked that vacancy (the same test as the vacancy's batch page). Anyone else gets "Page Not Found". |
| F28 | Audit log: one filter that was not valid (a date that is no date, a category that does not exist) threw away all the filters. The page, the CSV file and the printable report then held the whole log without saying so. | Only the invalid filter is left out, and a notice on the page names it. No CSV or printable report is made while a filter is not valid. |
| F29 | COS Level 1, one batch, waiting for a candidate still with the Secretariat: the Chief's queue said "Exam", the exam page said "no candidates", and nothing said why. | The exam page and the vacancy's batch page say that the batch takes the exam together, and name who it is waiting for. |
| F30 | An address with no button anywhere still lent one Level 2 application to the Secretariat when a request was typed by hand, splitting the batch between offices. | Refused: "One application can't be lent on its own. Lend the whole batch from the vacancy's page." |
| F31 | In a round with more than one slot, the pick page still listed and pre-ticked the person already picked, and pre-filled the notes of the last pick (also in the next round). | People already picked in the open round are not offered again. The form starts from a saved draft only. |
| F32 | Reopening a withdrawn application told the applicant nothing, although they hold an email saying the withdrawal was recorded. A reopened Level 2 application came back to the Chief while the rest of its batch was on loan, with no word about it. | The applicant gets an email (English or Filipino) that the application is open again. The Chief is told to take the batch back so the applications are worked together. |
| F33 | Audit log: "From" after "To" gave an empty list with no message. | The notice says: "To: This date is before the From date." |
| F34 | Four tiny ones: a take-back with a reason and a reference that is too long answered "Record why"; a page number that is not a number gave "Page Not Found" on the queue and Past Records; the note on a selection round had no length limit; "Results waiting to be sent" still counted a vacancy the staff member applied for. | The message names the box that is wrong; the first (or last) page is shown; the note is limited to 500 characters; that vacancy is left out. |

### Decisions taken in the second hunt

The office may want a different rule for any of these.

1. **The COS pick waits for everyone** (one-batch vacancies only), as the CAR does.
2. **For an open pool, each office works its own batch.** The alternative, making the
   earlier applicants wait for every new one, would never end on a vacancy that never
   closes.
3. **No reopening into a final CAR.** The Appointing Authority returns the CAR first. The
   alternative, reopening and silently leaving the person out, is the fault itself.
4. **A one-batch COS round that holds only a saved draft has decided nothing.** Someone
   reopened then joins it. Once a pick was finalized in it, the list of who competed is
   fixed, even if that pick is taken back later.
5. **Only a withdrawn application's reopening is emailed.** Other closed applicants have
   not been told a result yet, so there is nothing to correct.
6. **A report is refused, not narrowed,** when a filter is not valid: a file that silently
   uses fewer filters than were asked for is what went wrong.

### How the second hunt and its fixes were checked

- One test per fault. One older test described the F23 fault as correct behaviour (a pick
  that left an applicant behind at screening); it was rewritten to the new rule.
- In a live browser on a throwaway database: F23 (the page and a request typed by hand),
  F25, F27, F28, F29, F33, and the page number of F34. The rest by their tests.
- F26 on PostgreSQL, on its own throwaway database (never the office's): each pair of steps
  was called from two connections at the same instant, 21 races in all. Before the fix they
  gave the results in the table above. After it, no race left a record written twice or
  two decisions standing: where both presses could not be right, one went through and the
  other got a plain message. The ordinary tests run on SQLite, which cannot race, so they
  check that each guarded step takes the lock and that a pick from an out-of-date page is
  refused.

### Still not covered

- The HRMPSB member's and the Appointing Authority's pages beyond their forms.
- Two presses at the same instant through real web pages. The steps behind the pages were
  raced, not the pages themselves.
- A one-batch COS vacancy with more than one slot, and sending results for an open pool.

## For whoever updates a server

This work adds three migrations: `0113_error_proofing_audit_action`,
`0114_own_application_audit_action` and `0115_application_reopened_notice`. Each only adds
a label (the audit log entries "Interview Ratings Removed" and "Own Application Access
Refused", and the email type "Application opened again"). Run `python manage.py migrate`
after updating.

Added 7 December 2026: Round 17 (the Director's selection rule, `docs/workflow-rules.md`)
adds one more migration, `0116_final_selection_any_applicant`. Unlike the three above it
changes the selection record itself: a selection can be saved for an applicant who is not
ranked on the CAR, and a new column keeps where that application stood. Run
`python manage.py migrate` after updating.
The User Manual pictures of the Director's page need retaking.
