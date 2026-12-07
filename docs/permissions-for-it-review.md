# Permissions per account — draft list for IT review

*DOH–CHD CALABARZON Recruitment Portal · December 2026 · draft for the IT department*

The IT department asked for permissions besides the user roles: a way to let one
account do a certain action, or stop it, without changing its role. This is now
built. This page lists every permission so IT can check it before the office
formally accepts the system. The questions at the end need IT's answer.

## How it works

- **Every account starts with the usual permissions of its role.** These are
  exactly what each role could do before this change, so nothing changed for
  anyone until the System Administrator changes it.
- **The System Administrator can change one account at a time**, on the
  account's **Permissions** page (Accounts → the account → Permissions). Each
  permission has an on/off switch.
  - **Take away** a permission the role usually has. Example: stop one
    Secretariat account from screening applications.
  - **Give** a permission the role does not usually have, only where the list
    below allows it. Example: let a Secretariat account change the Office Policy
    while the HRM Chief is on leave.
- **Every change needs a written reason.** The reason, who made the change and
  when are saved with the change and written to the audit log.
- **Nobody can change their own permissions.** A second System Administrator
  has to do it.
- **Changing an account's role clears its changes.** The account then has the
  usual permissions of the new role. The clearing is written to the audit log.
- **The account list marks accounts with changed permissions**, and the account
  page lists each change with its reason.
- **Taking something away never opens a case to anyone else.** The level rule
  still decides who handles each case. Taking work away only narrows it.
- **The account sees what it can no longer do.** Its buttons and links for that
  work are gone, and a case step whose work was taken away says "You can only
  read this step". A forced attempt is refused with "Your account isn't allowed
  to do this."
- If an account is the only active one of its role that can do something, the
  page warns before it is taken away (the work would wait until someone can).

## The list

"Usual roles" are the roles that have the permission by default. "Can be given
to" is the only other role that may be given it.

### Vacancies and office settings

| Permission | What it covers | Usual roles | Can be given to |
|---|---|---|---|
| Create and edit vacancies | Create, edit, publish, pause and close vacancies, and set a vacancy's scoring weights. | Secretariat, HRM Chief | — |
| Cancel a vacancy | Cancel a published vacancy. This closes every open application in it and emails the applicants. | Secretariat, HRM Chief | — |
| Edit the position list | Add and update the official position references that vacancies are built from. | Secretariat, HRM Chief, System Administrator | — |
| Change the Office Policy | Change the office-wide rules on the Office Policy page. | HRM Chief | Secretariat |

### Case work

Case work follows the level rule: Level 1 cases go to the Secretariat and
Level 2 cases to the HRM Chief. These permissions can be taken away from an
account, but not given to another role.

| Permission | What it covers | Usual roles | Can be given to |
|---|---|---|---|
| Screen applications | Check documents, decide who qualifies, return documents for correction, give more time to correct them, and remove an applicant who missed the deadline. | Secretariat, HRM Chief | — |
| Run the exam | Schedule the exam and record scores, absences and waivers. | Secretariat, HRM Chief | — |
| Run the interview | Schedule interviews, type in the panel's paper rating sheets, record absences, and rate COS interviews. | Secretariat, HRM Chief | — |
| Prepare the CAR | Build, finalize and print the Comparative Assessment Report. | Secretariat | — |
| Lend a batch to the other office | Send a vacancy's batch to the HRM Chief or the Secretariat, and take it back. | Secretariat, HRM Chief | — |
| Reopen a finished step | Unlock a finished step of a case so it can be corrected. | HRM Chief | — |
| Record a withdrawal | Record that an applicant has withdrawn their application. | Secretariat, HRM Chief | — |
| Correct an applicant's contact details | Fix an applicant's email address or phone number. | Secretariat, HRM Chief | — |
| Email applicants | Send an applicant a reminder, and send a failed email again. | Secretariat, HRM Chief | — |
| Send the results | After the memo is posted, send a vacancy's final results to its applicants. | Secretariat, HRM Chief | — |
| Track completion and close cases | Record the chosen applicant's requirements, send the checklist email, and close the case. | Secretariat, HRM Chief | — |

### Records

| Permission | What it covers | Usual roles | Can be given to |
|---|---|---|---|
| Download a case's records | Download a case's full record package: documents, history and file fingerprints. | Secretariat, HRM Chief, Appointing Authority | — |
| See the audit log | Search, print and download the audit log of everything done in the system. | System Administrator (always; cannot be taken away) | HRM Chief |

## Always the same

These rules never change for any account. They are not on the Permissions page,
so no permission can lift them.

- **Level routing.** Level 1 cases go to the Secretariat and Level 2 cases to
  the HRM Chief. The Secretariat never handles a Level 2 case unless the HRM
  Chief gives a special authorization, which is recorded.
- **Panel rating.** Only the HRMPSB members on a vacancy's panel rate its
  applicants. The office can only type in their paper rating sheets.
- **Final choice.** Only the Appointing Authority chooses for Plantilla
  vacancies, and only they can return the CAR or take the choice back. They may
  choose anyone who applied for the vacancy, with a written reason where the
  rule asks for one (the HRMU's rule of 7 December 2026, in
  docs/workflow-rules.md). The HRM Chief chooses for COS vacancies.
- **Accounts and permissions.** Only the System Administrator manages accounts,
  permissions, maintenance and the audit log archives, and every System
  Administrator always sees the audit log. Nobody can change their own
  permissions.

## What gets recorded

Each change writes one audit log entry, **Permission Changed**, with:

- who made it and when;
- whose account, and its role at the time;
- the permission and what happened to it (given, taken away, or back to the
  usual);
- the reason.

A role change that clears an account's changes writes one entry listing what was
cleared.

## Questions for IT

1. **Is anything missing from the list?** Is there another action IT wants to
   control per account?
2. **"See the audit log" can be given to an HRM Chief account only.** Should any
   other role be allowed to get it?
3. **"Change the Office Policy" can be given to a Secretariat account only**
   (for example, an acting HRM Chief). Is that right?
4. **Case work can only be taken away, never given to another role**, because of
   the level rule. Is that right?
5. **One System Administrator is enough to make a change** (but never to their
   own account). Should a second administrator have to approve each change?
6. **Changes stay until someone removes them.** Should a change made for a short
   period (for example, an acting assignment) end on a set date by itself?

## For IT staff: where it is in the code

- `recruitment/action_permissions.py` — the list above, the role defaults and
  the rules that never change.
- `recruitment/services/account_permissions.py` — who may change permissions,
  saving a change, and clearing changes on a role change.
- `recruitment/models.py` — `AccountPermission` (one row per changed permission
  per account) and the `account_permission_changed` audit action.
- The Permissions page: `/internal/users/<account id>/permissions/`
  (System Administrator only).
- Tests: `recruitment/tests/test_account_permissions.py`.
