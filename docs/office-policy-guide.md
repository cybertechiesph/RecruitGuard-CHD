# Office Policy Guide — DOH–CHD CALABARZON Recruitment Portal

*A one-page guide for the office. No technical knowledge needed.*

The portal separates two kinds of rules:

- **Rules that never change** — the ones civil-service practice fixes. These
  are built into the system and no one needs to manage them.
- **Rules the office chooses** — the ones that reasonably differ between
  offices or over time. These live on one screen, the **Office Policy** page,
  where the HRM Chief can change them. Every change is recorded in the audit
  log with who changed it and when.

Nothing on this page requires a programmer. If office practice differs from a
setting below, the HRM Chief flips the switch and the system follows.

## The settings (and how they ship)

Open **Office Policy** from the sidebar (visible to the HRM Chief, and to a
Secretariat account the System Administrator has given it to).

1. **Extending a vacancy after the exam is scheduled — OFF.**
   Once an examination has been scheduled, the publication period can no
   longer be extended; late applicants would form a second cohort that never
   sat the same exam. If more applicants are needed, cancel and re-publish.
   *Turn ON only if the office genuinely runs second sittings.*

2. **Extending a document-resubmission deadline — ON.**
   When an applicant is given 2 weeks to fix a document and needs more time,
   the reviewer can extend the deadline. The extension requires a reason, is
   recorded, and the applicant is emailed the new date. Nothing ever forfeits
   automatically.

3. **Who decides an interview no-show — the HR support office.**
   When a Plantilla candidate misses the panel interview, the HR office that
   schedules interviews receives the letter of intent and decides reschedule
   or not-proceed. *Switch to "stage owner / panel" if the board itself should
   decide.*

4. **The owning office may record withdrawals while the other office holds the batch — ON.**
   An applicant's withdrawal letter usually arrives at the HR office. The
   owning office (Secretariat for Level 1, HRM Chief for Level 2) always
   records it while the application is with the HRMPSB panel or the Director: the
   panel reviews candidates blind and the Director's page holds the decision
   only, so neither records withdrawals. This switch covers the one remaining
   situation: when the owning office has lent its batch to the other office, ON
   lets the owning office still record a withdrawal; OFF leaves it to the
   office holding the batch.

5. **When a selection can no longer be rescinded — once a contract or
   appointment reference is recorded.**
   Up to that point, a wrongly recorded selection can be rescinded with a
   reason (the candidate pool is restored and everyone affected is notified
   that the decision is under review). After the appointment papers exist, a
   revocation is a separation matter, outside recruitment. Rescinding also
   voids the appointee's completion checklist so nothing stale carries over.
   If the Director had selected an applicant who was not ranked on the CAR,
   that applicant returns to where their application stood, and the ranked
   candidates come back to the Director for a new decision.

6. **COS postings filling several positions — OFF.**
   A single-batch COS posting fills one position. *Turn ON to let a posting
   declare "positions to fill" (for example, three nurses on one posting),
   and its selection round will allow that many picks.*

7. **Suspend and Close require a reason — ON.**
   Pausing or closing a vacancy asks for a short reason, which lands in the
   audit trail next to the action.

8. **Hide applicant names — OFF.**
   OFF: staff and HRMPSB panel members see applicants by name. ON: staff
   pages show application numbers instead of names and the panel sees candidate
   codes (like C-01), so ratings rest on merit. The official CAR filing copy
   always shows names.

9. **When the system can't read a PDS or Work Experience Sheet — Refuse it.**
   The portal checks that the file in these two slots really is the form.
   A blurry or dark photo cannot be checked. *Refuse it*: the applicant must
   send a clearer photo or a PDF. *Accept it and mark it for the reviewer*:
   the file is let through, and at screening it carries the note "Accepted
   without a check". The old 2017 form and a file that is clearly another
   document are refused whatever is chosen here.

10. **Standing HRMPSB panel — nobody ticked.**
   Tick the chair, vice chair and HR member: they sit on every vacancy's
   panel, and end-user members are added per vacancy on its rating-sheet
   page. Left empty, every HRMPSB member sits on every panel.

## Decisions that are built in (no switch)

These reflect how the system protects the public record. Each can still be
changed later — it is a small, well-marked adjustment — but they are not
day-to-day settings:

- A **published closing date can never be moved earlier**. Corrections go
  through Suspend or Cancel, never a quiet shortening.
- A **cancelled vacancy stays cancelled**. Running the recruitment again means
  publishing a new vacancy with a new code.
- An applicant who **withdrew**, or whose **vacancy was cancelled**, may apply
  again; a rejected applicant may not.
- The office can **correct an applicant's email or phone** (with a reason);
  both the old and new address are notified.
- For a Plantilla vacancy the **Director may select anyone who applied**,
  ranked on the CAR or not. This is the HRMU's rule of 7 December 2026: "the
  Director can choose anyone who applied for the vacancy with no exception,
  but yes with a written reason". It replaces the earlier "top five / deep
  selection" rule. The Director opens a vacancy straight onto its CAR, which
  lists everyone who applied: the ranked candidates, then the other
  applicants with the reason each is not ranked. A written reason is asked
  for whenever the pick is not the board's recommendation, and always for an
  applicant who is not ranked. Only people who are no longer applicants
  cannot be selected: one who withdrew, one whose vacancy was cancelled, one
  whose application was never sent in, one already selected, and one whose
  details were erased after three years. COS vacancies are not changed.
- The Appointing Authority can **select past a withdrawal**, or record
  **"No appointment — failure of search"**, closing the remaining candidates
  properly instead of leaving the vacancy stuck.
- The board may **recommend no candidate** (with its reasons); any selection
  from such a report requires a written justification.
- The **Comparative Assessment Report** carries its deliberation date and the
  number of members present, and returning it to the board corrects only the
  ETE ratings and the recommendation — finalized exam and interview scores
  stay locked.
- Completion requirements record the **date the hard copy was actually
  received**, so "late" means late in fact.
- If a communicated result is ever reversed, the applicant receives a
  **neutral "decision under review" notice** — no one is left believing an
  outcome that no longer stands.
- **Nobody is told the final result before the memo is posted.** Recording
  the decision holds every result of the vacancy; the office that owns the
  level (Secretariat for Level 1, HRM Chief for Level 2) ticks that the memo
  is posted, gives its date, and sends all the results at once.
- An **absent or waived exam candidate gets no score**, never a zero; the
  portal refuses one.
- **Applicant details are erased three years after an application closes**
  (`RECORD_RETENTION_YEARS` on the server); a short record without the name
  is kept, and the applicant's privacy notice shows the same number of years.
- The System Administrator can **narrow what one account may do**, but never
  hands application work to another role: the level rule always decides who handles
  an application (docs/permissions-for-it-review.md).

*Document version: 2026-12-07 (client acceptance fixes; the Director's selection rule of
7 December 2026). Prepared as part of the system turnover; the technical record behind every
rule here is docs/system-logic-audit-2-findings.md §9, and the Director's selection rule is in
docs/workflow-rules.md.*
