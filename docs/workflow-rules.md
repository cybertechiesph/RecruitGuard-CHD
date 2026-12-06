# Workflow Rules

Client-specific operational interpretation is documented in
`docs/client-workflow-alignment.md`. The FRS remains the high-level baseline;
the alignment document clarifies how Secretariat, HRMPSB, Appointing Authority,
and COS responsibilities should be implemented.

## Shared Workflow Principles
- One shared platform
- One shared workflow engine
- Two branches: Plantilla and COS
- One valid application creates one recruitment case
- Stage progression is enforced
- Stage skipping is not allowed
- Finalized outputs may be stage-locked
- Controlled reopen may be allowed only through authorized action and audit logging

## The workflow table

The steps each branch and level goes through, the stage of each step and who handles it.
This block is generated from `recruitment/services/workflow_map.py` by
`python manage.py print_workflow_map --write`; a test fails if it differs from the code, so
change the workflow there and regenerate.

<!-- workflow-map:start -->
#### Plantilla, Level 1

| # | Step | Stage | Handled by | Case sections |
|---|---|---|---|---|
| 1 | Screening | Secretariat Review | Secretariat | Screening |
| 2 | Exam | Secretariat Review | Secretariat | Exam |
| 3 | Interview | HRMPSB Review | HRMPSB Member | Interview |
| 4 | Comparative Assessment | HRMPSB Review | HRMPSB Member | Comparative Assessment |
| 5 | Decision | Appointing Authority Review | Appointing Authority | Decision |
| 6 | Completion | Completion Tracking | Secretariat | Completion |

#### Plantilla, Level 2

| # | Step | Stage | Handled by | Case sections |
|---|---|---|---|---|
| 1 | Screening | HRM Chief Review | HRM Chief | Screening |
| 2 | Exam | HRM Chief Review | HRM Chief | Exam |
| 3 | Interview | HRMPSB Review | HRMPSB Member | Interview |
| 4 | Comparative Assessment | HRMPSB Review | HRMPSB Member | Comparative Assessment |
| 5 | Decision | Appointing Authority Review | Appointing Authority | Decision |
| 6 | Completion | Completion Tracking | HRM Chief | Completion |

#### COS, Level 1

| # | Step | Stage | Handled by | Case sections |
|---|---|---|---|---|
| 1 | Screening | Secretariat Review | Secretariat | Screening |
| 2 | Exam | Secretariat Review | Secretariat | Exam |
| 3 | HRM Chief re-check | HRM Chief Review | HRM Chief | Screening, Exam |
| 4 | Interview | HRM Chief Review | HRM Chief | Interview |
| 5 | Selection | HRM Chief Review | HRM Chief | Deliberation, Decision |
| 6 | Completion | Completion Tracking | Secretariat | Completion |

#### COS, Level 2

| # | Step | Stage | Handled by | Case sections |
|---|---|---|---|---|
| 1 | Screening | HRM Chief Review | HRM Chief | Screening |
| 2 | Exam | HRM Chief Review | HRM Chief | Exam |
| 3 | Interview | HRM Chief Review | HRM Chief | Interview |
| 4 | Selection | HRM Chief Review | HRM Chief | Deliberation, Decision |
| 5 | Completion | Completion Tracking | HRM Chief | Completion |

Selection is deliberated at: COS: HRM Chief Review; Plantilla: HRMPSB Review.
<!-- workflow-map:end -->

## Plantilla Branch
- Stricter policy-aware workflow
- Uses formal vacancy/publication handling with a default 14-calendar-day (editable) publication/intake period
- May include screening, examination, interview, deliberation, CAR, decision, and completion tracking where applicable

## COS Branch
- Lighter flexible workflow
- May use openings or pooling intake
- Not identical to Plantilla
- Steps are applied where applicable
- No additional COS-specific actor is introduced beyond current internal roles
- After HRM Chief deliberation, COS selection may be recorded by the HRM Chief and routed directly to completion tracking; Appointing Authority signing is not part of the COS path.

### Level 1 COS is two-pass — this is the approved source (SL-05, 2026-07-26)

An earlier audit prompt described Level 1 COS as "Secretariat screening/exam → HRM Chief
interview", implying the Chief starts at interview. That was an oversimplification. The
approved rule is:

- **Level 1 COS is two-pass.** The Secretariat performs the first screening and examination
  pass. Finalizing the Secretariat exam routes the case to HRM Chief Review, where the Chief
  performs an **independent validation** of screening and examination before the interview.
  The client's own account of the process is the basis: "kadalasan ako po ang initial review,
  at siya po ang final approval lalo na sa higher-level positions."
- **The passes are independent, not a re-keying exercise.** The Chief sees the Secretariat's
  finalized results read-only as the first-pass basis (the "Earlier review — Secretariat"
  card) and records their own findings. One-click accelerators prefill the Chief's
  still-editable forms: "Copy document checks from the Secretariat's review" on screening
  (the Qualified/Not qualified decision is left to the Chief), and "Copy scores from the
  earlier review" on the batch exam page. They are conveniences, never an auto-accept.
- **Rule for disagreement.** Each pass is a stage-local finalized record and neither
  overwrites the other. The record finalized at the case's **current** stage is the operative
  one for that stage and for everything downstream of it; the earlier pass is preserved
  intact as the first-pass basis and remains visible and auditable. A disagreement is
  therefore recorded as two attributable findings, never silently reconciled.
- **One sitting, one schedule, one notice.** The Chief's validation never invents a second
  examination schedule and never re-emails the applicant an invitation for an exam already
  taken: a notified schedule from any prior review stage satisfies the schedule-before-record
  guard (WF-12).
- **Level 2 COS is unaffected** — it begins directly with HRM Chief screening and examination.

### A missed exam or interview (December 2026)

- An absence waits for the office's decision: another sitting, or the application does not
  proceed. Nothing happens on a timer.
- **Another sitting needs the applicant's letter of intent on file.** The portal refuses
  "rescheduled" until the letter is filed on that absence. Ending the application needs no
  letter.

### One batch and open pool: who waits for whom (December 2026)

- **A one-batch COS vacancy picks once, among everyone.** The HRM Chief's pick cannot be
  saved or finalized while an applicant of that vacancy is still at screening, the exam or
  the interview, waiting for another sitting after an absence, or waiting for corrected
  documents. The page names who is waiting and why. To go ahead without someone, the office
  closes that application first. This is the COS twin of the rule that the CAR waits.
- **An open pool does not wait.** People keep applying, so its applications are usually
  split: earlier ones with the HRM Chief, newer ones still with the Secretariat. Each office
  runs the exam for the applications at its own step. A pick is made among whoever has
  reached the deliberation; the others join the next round.
- **No coming back into a comparison already made.** An application closed before the
  comparison of its vacancy cannot be reopened once that comparison is final without it:
  for Plantilla, a finalized CAR (the Appointing Authority returns the CAR first); for a
  one-batch COS vacancy, a selection round in which a pick was finalized.

## Appointing Authority Selection Rules
- Plantilla Appointing Authority selection is recorded from the finalized vacancy-level CAR.
- Selection should be from the top five ranked CAR candidates where practicable.
- Selecting outside the top five requires a recorded deep-selection justification.
- If the Appointing Authority does not agree with the CAR, the CAR may be returned for HRMPSB reassessment. The returned CAR version is preserved, active cases route back to HRMPSB, and a new CAR version must be finalized before selection can continue.

## Routing Principles
- Level 1 -> Secretariat
- Level 2 -> HRM Chief
- Secretariat must not process Level 2 cases
- Secretariat may process Level 2 cases only through a specific HRM Chief handoff
- Controlled handoff/override must be explicitly implemented and audit-logged
- Handoff between Secretariat and HRM Chief is handler reassignment; the case's official workflow stage remains universal
- When a finalized output completes a handler-changing boundary, the workflow engine shall automatically route the case to the next designated handler

## Exceptional but legitimate exits (SL-06, SL-10, SL-11, 2026-07-26)

Three things happen in real recruitment that the workflow previously had no state for.
Each is now a distinct, audited outcome — none of them is a rejection, and none of them
may be recorded as one.

- **The candidate did not attend** a scheduled examination or interview. Recorded as an
  absence with no score attached, never as a zero. The applicant may send the letter of
  intent the office already invites in every exam invitation and interview notice; it is
  filed against the absence. The office then decides **reschedule** or **the application
  does not proceed**, with a required reason. Nothing here is decided by a timer. A waived
  examination is already an office decision and stays immediately terminal.
- **The applicant withdrew.** Recorded by the office at the applicant's request, with the
  request itself kept as evidence. The case closes as *withdrawn*, leaves every active
  pool, and the applicant receives a confirmation that says so. Available at any stage
  before selection; a selected appointee who withdraws needs the selection rescinded
  instead.
- **The office cancelled the vacancy.** One audited transition with a required reason. The
  posting stops accepting anything, every in-flight application closes with a
  *vacancy cancelled* disposition, and each applicant is told the recruitment was
  cancelled and that this is not an assessment of their qualifications. Distinct from
  Suspended (a temporary intake pause that leaves processing running) and from Closed (the
  ordinary end of the intake period). Authorized by the roles that may close a posting —
  a default the client may narrow.

## Scope Boundaries
- Recruitment only
- Full onboarding is out of scope
- Offboarding, termination, payroll, and post-hiring employee lifecycle functions are out of scope
