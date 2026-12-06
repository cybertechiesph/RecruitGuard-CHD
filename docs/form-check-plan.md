# Form check for the PDS and the Work Experience Sheet — plan

*DOH–CHD CALABARZON Recruitment Portal · 6 December 2026 · Rounds 9A (the checker), 9B (the applicant side), 9C (the office side) and 9D (proving, the server, the guides) are built*

## What the IT department asked for

On the applicant portal, when a document has an official template, the system
should check that the right file was sent. They do not want to receive a file
that is wrong: the check must happen first.

Two required documents have an official template that the portal itself hands
out: the **Personal Data Sheet** (CS Form No. 212, Revised 2026) and the
**Work Experience Sheet**. The other documents (diploma, transcript,
certificates, licence, cover letter) look different from every school and
agency, so there is nothing fixed to check them against. This plan covers the
PDS and the WES only.

## What the portal checked before this work

- The file is a real PDF, JPG or PNG, under 5 MB, not password-protected.
- The same file is not used twice (in one document or in two documents).
- A typed PDF of the old 2017 PDS got a warning. Nothing was refused for it.

It never looked at what the file says, so any PDF was accepted in any slot.

## The idea

Every real PDS carries the same printed words, and the portal can look for them.

| Where | Words printed on the form |
|---|---|
| PDS, top of page 1 | `CS Form No. 212`, `Revised 2026`, and the title `PERSONAL DATA SHEET` on a line of its own |
| PDS, bottom of every page | `CS FORM 212 (Revised 2026), Page 1 of 4` … `Page 4 of 4` |
| WES, top of page 1 | the title `WORK EXPERIENCE SHEET` on a line of its own |

A diploma or a résumé does not have these words. The old form says
`Revised 2017`. The title must stand **on a line of its own**: the CSC guide
says "Guide to Filling Out the Personal Data Sheet" in its heading, and page 1
of the PDS mentions the Work Experience Sheet in its warning line, so looking
for the words anywhere on the page would accept the wrong file.

## How the portal reads a file

| Kind of file | How it is read | New tool needed |
|---|---|---|
| A PDF typed on a computer (the 2026 form allows e-signatures) | The text is read straight from the PDF | None — `pypdf` is already installed |
| A scan or a phone photo (a picture) | A text reader looks at the top and the bottom strip of each page | **Tesseract OCR** |

Tesseract is free, open-source, and runs on the office's own server. No
applicant file is sent anywhere. It is one extra program installed on the
server (`apt-get install tesseract-ocr`); the portal calls it directly, so no
new Python package is added. **It is outside the locked technology stack; the
team approved adding it on 6 December 2026.** `AGENTS.md` and the README get
the new line (done in Round 9A).

## The answers the check can give

| Answer | When | What happens |
|---|---|---|
| **Recognised** | Page 1 has the title on its own line and the form number, and the year reads 2026 at least twice | Accepted. The slot shows "Recognised: Personal Data Sheet (2026)". |
| **Old form** | It is the PDS, and an older year (for example 2017) reads at least twice | Refused: "This is the 2017 form. Please use the 2026 form," with the link to it. |
| **Not the form** | The file is readable but the form's words are not there | Refused: "This is not the Personal Data Sheet." |
| **Can't read** | The picture is too blurry, dark or small to read | Refused: "We can't read this. Take a clearer photo: flat, in good light, the whole page." |
| **Form seen, year not confirmed** | It is the PDS, but the small print with the year was read only once or not at all | Accepted, with a note for the reviewer: "Version not confirmed". |

Two rules keep the check honest:

- **The year is never trusted from one reading.** In testing the reader once
  read "2026" as "2005" and once as "2028". Each page carries the year, so the
  check takes the year that most readings agree on and never refuses a file as
  "old" on a single reading.
- **The check only says the file is the form.** It does not say the form is
  filled in, true, or signed. A blank PDS would pass. The reviewer still checks
  that at screening.

## Where the gate sits

- **At upload**, the applicant sees the answer at once, on the document's own
  slot.
- **At "Submit my application"**, the portal refuses to submit while the PDS or
  the WES slot is not recognised. So the office never receives an application
  with a wrong file in those slots.
- At Submit the PDS must also have its four pages; the message says which page
  is missing when the page numbers could be read.
- The same check runs when an applicant sends a corrected PDS or WES after a
  return, and a document reused from an earlier application keeps its answer.

## What the office controls

One new Office Policy choice, in the same style as the others:

**"When the system can't read a PDS or Work Experience Sheet"** — *Refuse it*
(starts here, as IT asked) or *Accept it and mark it for the reviewer*.

"Old form" and "Not the form" are always refused; the choice covers only files
the reader cannot read. The office can loosen it if honest applicants with poor
cameras get stuck. Every change is in the audit log, like the other choices.

## What staff and the records show

- At screening, the document shows what the check found: "Recognised: PDS,
  Revised 2026, pages 1–4", or "Version not confirmed", or "Accepted without a
  check" (when the policy allowed an unreadable file).
- A refused upload is **not kept**. One audit entry records that an upload was
  refused, for which document and why, without the file.
- The words the reader saw are not stored; only the answer is.

## Does it work? The test on 6 December 2026

Before planning, the reader was tried on 129 test pictures made from the blank
forms: clean scans, low-quality scans, and imitation phone photos (tilted,
shadowed, soft, dim, sideways, upside down). Two unrelated documents (the CSC
guide and a manual) and a copy of the PDS with the year changed to 2017 stood
in for wrong files.

| Test file | Sets tried | Result |
|---|---|---|
| Wrong document | 22 | **0 accepted.** All 22 refused. |
| PDS with the year 2017 | 11 | **0 accepted as current.** 6 refused as old; 3 "form seen, year not confirmed"; 2 unreadable. |
| Current PDS | 11 | 7 recognised; 2 "form seen, year not confirmed"; 2 unreadable (the two deliberately bad pictures, about 1 megapixel or less and blurred). |
| Work Experience Sheet | 11 | 9 recognised; 2 unreadable (the same two bad pictures). |
| Typed PDFs (no reader needed) | 4 | All 4 right: PDS recognised with pages 1–4, 2017 copy caught, WES recognised, guide refused. |

Reading a four-page document took 2 to 11 seconds on the development laptop.

What this test does **not** prove:

- The photos were imitations made on a computer. Real cameras behave
  differently, so real photos must be tried before the gate is turned on.
  (The team could not get any. Round 9D says what was done instead.)
- The 2017 sample was the 2026 layout with the year changed. A real 2017 form
  must be tried too. (It could not be obtained: see Round 9D.)
- Pictures tilted more than a little, or out of focus, were recognised as the
  PDS but the small print could not be confirmed. The build must straighten
  pictures before reading; the first try at this already helped. (Round 9A
  fixed the tilted ones; out-of-focus pictures are still "can't read".)

The test scripts and results are kept in
`Documents/form-check-feasibility/` (outside the repository).

## Round 9A — what was built, and how it scored

Built on 6 December 2026. The portal started using the checker in Round 9B
(below).

- `recruitment/form_check.py` — the checker. `check_form(document, files)` gives
  one of the answers above for the PDS or the WES, and nothing for any other
  document.
- `python manage.py form_check` — tells whether the text reader is installed
  and working. With `--form pds` or `--form wes` and one or more files, it
  prints the answer for those files. Useful on a new server and for IT.
- Setting `FORM_CHECK_TESSERACT_CMD` (in `.env`) — where the Tesseract program
  is; `off` switches picture reading off.
- A sixth answer, **Not checked**: the file is a picture and no text reader is
  installed. Typed PDFs are still checked. Round 9B accepts such a picture and
  marks it "not checked" (see below).
- 54 automated tests. Most stand in for the reader, so they run anywhere; eight
  use the real reader and are skipped where it is not installed.

Three things were added while building, each because a test picture needed it:

- **Finding the tilt from the print only.** The first method looked at the
  whole picture, and a shadow or the table under the sheet hid an 8-degree tilt
  on most of the tilted test photos. The checker now looks only at the marks
  (what is darker than its own surroundings).
- **Cutting away the table around the sheet.** The form's words are looked for
  at the top and the bottom of the *page*, so the page has to be found in the
  photo first.
- **A long wrong file stays "Not the form".** When the reading time (25
  seconds) runs out, the answer comes from the pages already read.

The same 129 test pictures, read by the finished checker (55 sets of pages,
each tried in both slots):

| Test file | Sets | In the PDS slot | In the WES slot |
|---|---|---|---|
| Wrong document (guide, manual) | 22 | **0 accepted**: 18 not the form, 4 can't read | **0 accepted**: 18 not the form, 4 can't read |
| Current PDS | 11 | 8 recognised (2026); 3 can't read | **0 accepted**: 10 not the form ("this looks like the PDS"), 1 can't read |
| PDS with the year 2017 | 11 | **0 accepted as current**: 7 old form; 1 "form seen, year not confirmed"; 3 can't read | **0 accepted** |
| Work Experience Sheet | 11 | **0 accepted**: 10 not the form ("this looks like the WES"), 1 can't read | 10 recognised; 1 can't read |

- The three unreadable PDS sets are the two deliberately bad pictures and the
  out-of-focus one. In two of them the big title was read and the small print
  was not; in the worst one nothing was read. The applicant would be asked for
  a clearer picture.
- The tilted photos, which the first trial could not confirm, are now read on
  all four pages.
- The one 2017 set that got through as "year not confirmed" is the low-quality
  scan (100 dots per inch): the year was read on one page only. It would be
  accepted with the note "Version not confirmed" for the reviewer. This is the
  price of never calling a form old on a single reading.
- A readable four-page PDS took 5 to 8 seconds. The slowest set took 14
  seconds: the four out-of-focus pages, where the checker looks a second time
  for the small print.

These are still computer-made pictures. Round 9D (below) tried a second,
harder set, changed the checker a little, and read this set again.

## Round 9B — the applicant side: what was built

Built on 6 December 2026. The office side (the policy choice, the note at
screening, the audit entries) came in Round 9C (below).

What the applicant now meets on the PDS card and the WES card:

- **Each file is read as soon as it is added.** While this happens the card
  says "Checking that this is the right form…". A wrong file is refused and
  **not kept**, and the card says why:
  - another form: "This looks like the Work Experience Sheet, not the Personal
    Data Sheet. Add it to the Work Experience Sheet card instead."
  - the old form: "This is the 2017 Personal Data Sheet. The office accepts the
    Revised 2026 form only…"
  - another document: "This does not look like a page of the Personal Data
    Sheet…"
  - an unreadable picture: "We can't read this. Take a clearer photo: flat, in
    good light, with the whole page showing. Or upload the form as a PDF."
- **Photos are added page by page.** One page of the form is kept as a piece,
  and the card counts: "The Personal Data Sheet has 4 pages. 2 of 4 added so
  far." Until the form is whole the card says **Not ready yet**, and the bar at
  the bottom does not count it as ready.
- **When the form is whole** the card says "Recognised: Personal Data Sheet
  (Revised 2026)." or "Recognised: Work Experience Sheet."
- **Submit is refused** while either card is not recognised. The list of
  problems at the top of the page names the card and the reason.
- **Four pages.** A PDS with fewer than four pages cannot be submitted. For a
  typed file the message names the missing page ("Not found: page 3"). For
  photos the pages are only counted: a page number read from a photo is not
  trusted enough to name the missing one.
- **Corrected documents** sent after a return go through the same check, with
  or without JavaScript.
- **A document reused from an earlier application** brings its answer with it.
  One stored before this round is read again, once.
- The old warning about the 2017 form is gone; that form is now refused.
- Every new message is in English and in Filipino.

For the team:

- `recruitment/form_gate.py` holds the gate. It is called where the applicant's
  files come in: the upload, Submit, and the resubmission page.
- The answer is kept with the stored document (`DocumentFormCheck`, migration
  `0109`): which form, the answer, the year, the pages seen, and whether it was
  read as text or as a picture. Round 9C shows it to the reviewer. The words
  the reader saw are not kept.
- `python manage.py check --deploy` warns (`recruitment.W001`) when the text
  reader is not installed.
- 27 new tests for the gate and 2 more for the checker. Other tests run with
  the reader switched off, so they do not depend on Tesseract.

Decided while building:

- **A picture on a server with no text reader is accepted and marked "not
  checked".** The Round 9A note said it would be treated like "Can't read", but
  then a server without Tesseract would refuse every photo. Typed PDFs are
  still checked there, and the deploy check warns that the reader is missing.
- **"Can't read" was always refused in this round.** The office's choice to
  accept such a file and mark it came in Round 9C.
- **Files that do not come from an applicant are not checked**: the demo seeder
  and the office's own tools work as before.
- A typed PDF with almost no words on it is "not the form". It is not treated
  as a picture.

Checked in the browser (a throwaway database, synthetic files, the real text
reader): the four refusals above, the page count from 1 of 4 to recognised,
removing a page (back to "Not ready yet"), a typed PDF in place of the photos,
the same file twice, Submit refused at 3 of 4 pages and accepted when whole,
the Filipino wording, and a phone-width screen. A photo page took about 2 to 3
seconds. The resubmission page was not walked in the browser; the automated
tests cover it.

Limits found:

- A scanned PDF whose pictures cannot be taken out of the file is "can't
  read". The applicant is told to upload the form as photos or as a typed PDF.
- An extra sheet the applicant made (a continuation page without the form's
  printed words) is refused when it is added as a file of its own. Inside one
  PDF together with the form's pages it is accepted.

## Round 9C — the office side: what was built

Built on 6 December 2026.

- **The Office Policy choice.** On the Office Policy page: **"When the system
  can't read a PDS or Work Experience Sheet"**, with *Refuse it* (the value it
  starts on) and *Accept it and mark it for the reviewer*. Like the other
  choices, the HRM Chief changes it (or a Secretariat account the System
  Administrator gave it to), and the change is written to the audit log with
  the old and the new value.
- **What "Accept it and mark it" does.** A blurry or dark picture is kept. The
  applicant's card says: "We could not read this well enough to confirm it is
  the Work Experience Sheet. You may still submit it, and the HR office will
  check it. If it is not the right form, it will be sent back to you." The
  card shows this in amber, not green. Three things do not change:
  - the old 2017 form, the other form, and a readable file that is another
    document are still refused;
  - a PDS still needs four pages (an unreadable page can still be counted);
  - an old form is still caught when two of its other pages can be read.
- **The note at screening.** Beside the PDS and the Work Experience Sheet in
  the document list, the reviewer sees what the check found:
  - "Recognised: Personal Data Sheet, Revised 2026, pages 1 to 4." (for
    photos: "4 pages")
  - "Recognised: Work Experience Sheet."
  - "Version not confirmed: the year printed on it could not be read. Check
    that it is the Revised 2026 form."
  - "Accepted without a check: the system could not read this file, and
    Office Policy accepts such files. Check that it is the Work Experience
    Sheet."
  - "Not checked: this is a picture and the server has no text reader."
  The last three are marked in amber, so the reviewer knows to look.
- **The audit entry for a refused upload.** "Upload Refused by the Form
  Check", under *Documents & files*, on the case trail. It says which document
  and why (old form and its year, looks like the other form, not the form,
  could not be read, not the whole form), whether it was a PDF or a picture,
  and how many pages it had. The file is not kept, and neither is its name:
  a file name often carries the person's name.
- **The admin view.** In the Django admin (true superuser only), "Document
  form checks" lists every kept answer. It can be read and filtered, not
  changed.
- Migration `0110`. 19 new tests (`recruitment/tests/test_form_office.py`).
  `docs/office-policy-guide.md` describes the new choice.

Decided while building:

- **At most 30 refused uploads are written to the audit log for one
  application.** After that the uploads are still refused, only not logged, so
  a browser that keeps sending the same wrong file cannot fill the log.
- **A document with no kept answer shows no note** (one sent before the check
  existed, or put in by the demo seeder). The screen stays as it was for those.
- **With "Accept it and mark it", a blurry picture of a wrong document also
  gets through**, marked for the reviewer. That is what the choice means; the
  office decides whether the convenience is worth it.
- When the office goes back to *Refuse it*, a draft that already holds an
  unreadable file cannot be sent until the applicant replaces it.

Checked in the browser (a throwaway database, synthetic files, the real text
reader): the choice on the Office Policy page and its audit entry; an
unreadable photo refused, then accepted with the amber note after the choice
was changed; the old form still refused; the application sent; the two notes
on the screening page; the four refused uploads on the case trail with their
reasons. The admin view is covered by an automated test only.

## Round 9D — proving it without real pictures, the server and the guides

Built on 6 December 2026.

**The team could not get real pictures.** The round was planned around about
20 real phone photos and scans of the blank forms. None could be collected.
So the round did three other things instead: a second, harder set of
computer-made pictures; a watch on the refused uploads in the office's first
weeks; and the server set-up and the guides.

### The second set of pictures

195 new pictures, made a different way from the first 129 (true perspective
instead of a simple tilt, a table under the sheet, and faults the first set
did not have). Thirteen kinds of picture:

| Kind | What it imitates |
|---|---|
| Glare; glare on the foot | A lamp reflected on the paper; the same, right on the footer |
| Strong angle | The phone held low, so the far edge of the page is narrower |
| White desk | White paper on a white desk: the edge of the page is hard to find |
| Curled page | The sheet lifting at the edges |
| Low light | A dark room: grainy, low contrast |
| Heavy compression | A photo sent through a chat app first |
| Scanner app | Black and white only |
| Motion | The hand moved |
| Folds | A sheet that was folded in four |
| Thumb | A thumb over one edge |
| Screenshot | A small screenshot of the form on a phone |
| Sideways | The phone turned |

Seven documents: the current PDS, the 2017 copy, the Work Experience Sheet,
the CSC guide, the manual, and two new wrong documents drawn for this set: a
**letter** that names both forms inside a sentence, and a **certificate of
employment**. That makes 91 sets of pages, each tried in both slots.

### What the first run showed, and what was changed

No wrong document was accepted. But three things were wrong with the *reason*
the checker gave:

1. **Noise was counted as words.** In the low-light pictures the reader "saw"
   hundreds of letter groups in the grain. The checker counted them, decided
   the page was readable, and called a real PDS "not the form". The reader
   gives every word a score for how sure it is: clear print scores 90 and up,
   noise under 40. The checker now counts only the words the reader is sure of
   (60 and up).
2. **A clear letter or certificate was called unreadable.** The checker reads
   the top and the bottom of the page, and these documents have little there.
   With "Accept it and mark it" a clean certificate would have been let in.
   When the strips are clear but hold few words, the checker now reads the
   whole page before it decides.
3. **The footer of pages 2 to 4 was missed.** Those pages say what they are
   only in the small print at the foot. A readable page with no form wording
   now gets a second, closer look at the foot.

None of the three changes what counts as the form. They only move pages
between "can't read" and "not the form", and find more footers.

### The final numbers

The second set (91 sets of pages), read by the finished checker:

| Test file | Sets | In the PDS slot | In the WES slot |
|---|---|---|---|
| Wrong document (guide, manual, letter, certificate) | 52 | **0 accepted**: 43 not the form, 9 can't read | **0 accepted**: 43 not the form, 9 can't read |
| Current PDS | 13 | 6 recognised (2026); 3 "form seen, year not confirmed"; 4 can't read | **0 accepted**: 10 not the form ("this looks like the PDS"), 3 can't read |
| PDS with the year 2017 | 13 | **0 accepted as current**: 9 old form; 4 can't read | **0 accepted** |
| Work Experience Sheet | 13 | **0 accepted**: 10 not the form ("this looks like the WES"), 3 can't read | 9 recognised; 3 can't read; 1 not the form |

- The four unreadable PDS sets are low light, motion, heavy compression and
  the curled page. Before the changes, two of them were called "not the form".
- The one Work Experience Sheet called "not the form" is the low-light
  picture: parts of the page were read, the title was not. The message says
  "This does not look like a page of the Work Experience Sheet. If it is, take
  a clearer photo that shows the whole page."
- The nine unreadable wrong documents are the low-light and motion pictures
  and one heavily compressed one.
  With "Accept it and mark it" these would be let in, marked for the reviewer.
- The slowest set took 22 seconds (four low-light pages; the limit is 25).
  A readable four-page PDS took 4 to 9 seconds.

The first set (129 pictures, 55 sets), read again by the finished checker:

| Test file | Sets | In the PDS slot | In the WES slot |
|---|---|---|---|
| Wrong document (guide, manual) | 22 | **0 accepted**: 18 not the form, 4 can't read | **0 accepted**: 18 not the form, 4 can't read |
| Current PDS | 11 | 8 recognised (2026); 1 "form seen, year not confirmed"; 2 can't read | **0 accepted**: 10 not the form, 1 can't read |
| PDS with the year 2017 | 11 | **0 accepted as current**: 7 old form; 1 "form seen, year not confirmed"; 3 can't read | **0 accepted** |
| Work Experience Sheet | 11 | **0 accepted**: 10 not the form, 1 can't read | 10 recognised; 1 can't read |

The same as in Round 9A, with one difference: the out-of-focus PDS, which
could not be read then, is now seen as the form with its year not confirmed.
The slowest set took 15 seconds.

Both sets together: **324 pictures, 146 sets of pages, each in both slots. No
wrong document and no other form was accepted, and no old form was accepted as
the current one.** One old form, the low-quality scan of the first set, is let
through with the note "Version not confirmed" for the reviewer, as in Round 9A.

**One picture at a time.** An applicant who photographs the PDS adds four
pictures, and each is judged when it is added. Counting single pages of the
real form (current and 2017) in the second set, 104 pages:

| A single page was… | Before the changes | After |
|---|---|---|
| Kept as a page of the form | 58 | 65 |
| Refused: "does not look like a page of the PDS; if it is, take a clearer photo" | 37 | 17 |
| Refused: "we can't read this" | 9 | 22 |

So on deliberately hard pictures about six pages in ten were kept on the first
try, and the rest were sent back for a clearer photo. Nearly all of the 17 are
pages 2 to 4 whose footer was hidden (glare, a thumb, a curled edge) or too
small to read. In the first set, 59 of 74 single pages were
kept (56 before the changes). A typed PDF has none of these problems.

### What this still does not prove

- **The reading has never been tried on a real camera photo.** Every picture
  in both sets was made on a computer. The second set is harder and was made a
  different way, but it is still an imitation.
- **The real 2017 form was not tried.** The CSC site no longer lists it (only
  the Revised 2026 form), and the regional CSC sites refused the download.
  Nothing was downloaded. The stand-in is the 2026 layout with "Revised 2017"
  printed on it. The checker reads only the form number, the title, the year
  and the page footers, and the stand-in carries exactly those words, so it is
  a fair test of what the checker reads. It is not a test of the 2017 layout.
- The numbers 60 (a sure word) and 5 (a clear but sparse page) were chosen
  from the second set and then confirmed on the first. They may need changing
  after real photos are seen.

### The watch in the office's first weeks

Because of the above, the office is told to watch the check instead of
trusting it blindly. No new code: Round 9C already records every refused
upload.

- The System Administrator opens the Audit Log once a week, chooses
  *Documents & files*, and looks for **Upload Refused by the Form Check**.
- A few "Could not be read" are normal. If many honest applicants are stopped,
  the HRM Chief changes Office Policy choice 9 to *Accept it and mark it for
  the reviewer*.
- Pictures refused as "Not the form" are usually a real page with its bottom
  edge cut off. If there are many, applicants are advised to upload the form
  as one PDF.
- The reviewers are asked to report any wrong file that shows "Recognised".
- The starting value stays **Refuse it**, as IT asked.

This is written into the First-Week Checklist, the Operations guide and
`docs/operations-runbook.md`.

### How to test a real file later

`python manage.py form_check --form pds page1.jpg page2.jpg page3.jpg
page4.jpg` (or `--form wes file.pdf`) prints what the portal would answer.
Anyone with a real 2017 form or a real phone photo of a blank form can try it
on the server in a minute.

### The server and the guides

- `deploy/setup-demo-server.sh` installs `tesseract-ocr` and runs
  `manage.py form_check` at the end; it prints a warning when the reader does
  not work. The README and `docs/operations-runbook.md` say what happens
  without the reader and how to check it.
- **A server that is already running** (the demonstration server) needs
  `sudo apt-get install tesseract-ocr` once, by hand, and `migrate` (migrations
  `0109` and `0110`).
- The Help page of the Applicant Portal has a new answer, in English and
  Filipino: "Why was my PDS or Work Experience Sheet not accepted?"
- The guide sources (the working copy outside the repository, not the turnover
  package) were updated: First-Week Checklist, Office Policy Guide, User
  Manual, Installation and Setup Guide, Operations and Maintenance Guide, and
  one sentence in three quick guides. The turnover package was **not** rebuilt.
- 7 new tests for the checker and 1 for the Help page.

Checked in the browser: the new Help answer in English and in Filipino, at
desktop and phone width.

The scripts and results are in `Documents/form-check-feasibility/`
(`make_samples_round_9d.py`, `results5-…`, `results6-…`).

## Round 11 — the name check (built 7 December 2026)

### What IT asked for

After the form check, the IT department added one more wish: to avoid, as far as
possible, an applicant sending a file that is **not their own**, on purpose or
by mistake (a brother's diploma, another person's certificate), because it
causes delays. This covers every document, not only the PDS and the WES.

### The trial, and what it showed

Before building, a trial was run outside the app (7 December 2026): 35 made-up
pages for 8 invented applicants, pictured 12 ways each (425 pictures), read
with the reader the server already has. The rule for "found": the surname, and
every first name within ten words of it.

| Question | Result |
|---|---|
| Another person's name wrongly "found" | 0 of about 7,500 tries |
| Own name found, typed PDF | 33 of 33 |
| Own name found, ordinary print, clean scan | 34 of 34 |
| Own name found, ordinary print, ordinary phone photo | 88% |
| Own name found, ordinary print, poor photo | 64% |
| Own name found, decorative lettering (diplomas, certificates) | about 57% |
| Own name found, handwriting fonts | 33% (two of the four styles: never) |
| Own name found, a letter signed across the printed name | 17% |
| All pictures together | 61% found, 28% "page read, no name", 11% unreadable |

So:

- **A name that is found can be trusted.**
- **A name that is not found proves little.** Four in ten of the applicant's
  own papers would be "not found".

That rules out refusing a file for it: honest applicants would be stopped
again and again. The team chose **"ask once"**.

### What was built

1. **When a file is added**, the portal reads it and looks for the applicant's
   name (the first name and last name typed on the portal). Nothing is refused
   and nothing is shown for a file that carries the name. What was read is kept
   beside the draft file, encrypted like the file, and is deleted with it.
2. **Before Submit**, the applicant sees one list: "We could not read your name
   on these documents", with a tick box, "I checked these files. They are
   mine." The application is not sent without the tick. If every document
   carries the name, nothing is asked.
3. **The record.** The tick is written to the audit log (*Applicant Confirmed
   the Files Are Theirs*, under *Documents & files*) with the documents it
   covered. Each document keeps its answer.
4. **At screening**, each document shows a "Name check" line, and the documents
   to look at first are named above the list. The four answers:

| Answer | What the reviewer reads |
|---|---|
| Name read | "The applicant's name was read on this file." |
| Typed file without the name | The strong sign: a typed file is read exactly. "Check whose document it is." |
| Name not read | The page was read, the name was not found. Often handwriting, lettering or an unclear photo. |
| Could not be read | Too dark, blurred or small to read at all. |

A picture on a server with no text reader, and an application with no usable
name, are "not checked": the applicant is not asked and the reviewer is told.

### The rules for a name

- Capitals and accents do not count. "Ma." is "Maria".
- "Dela Cruz", "De la Cruz" and "Delacruz" are one surname.
- Jr., Sr., II, III and initials are left out.
- Either half of a hyphenated surname is enough (a married applicant's school
  papers carry the maiden name), when that half has five letters or more.
- The reader may slip on one letter of a name of five to seven letters, two on
  a longer one, none on a short one (Go, Lim, Jose).
- One answer for one document: the name on any of its files is enough (the
  PDS carries the name on page 1 only).
- The name is matched again at Submit against the name then on the page, so an
  applicant who corrects a typing mistake in their name is not asked for
  nothing. The files are not read a second time.

### How long it takes

A typed PDF: no time worth counting. A picture: reading stops at the first
look that finds the name, and no new look is started after 20 seconds.

The finished code was run on 110 of the trial pictures (clean scans, angled
photos, low-light photos, pages on their side), three at a time on a laptop:

| Question | Result |
|---|---|
| Another person's name "found" | 0 of 110 |
| Own name found | 63 of 110 (27 of 35 angled photos, 22 of 35 clean scans, 9 of 35 low-light photos, 5 of 5 sideways pages) |
| Wait added to the upload | half under 2.2 seconds, nine in ten under 13, the slowest 15 |

### What it does not do

- It never refuses a file.
- It cannot tell a namesake apart, nor a paper that names the applicant only
  as a signatory or a reference.
- An applicant who means to deceive can tick the box. The tick is a recorded
  statement, and the reviewer is pointed at the file; screening stays the real
  check.
- A married applicant whose papers carry a maiden name the portal does not
  know (the surname was replaced, not hyphenated) is asked, ticks, and the
  reviewer sees "name not read".
- A returned document that is sent again is read, and the reviewer sees the
  answer, but the applicant is not asked a second time there. The plain
  resubmission page used when JavaScript is off is not name-checked.
- One answer covers a whole document slot. Where a slot holds several separate
  papers (training certificates), one paper with the applicant's name is enough
  for the slot, so another person's certificate added beside it is not listed.
- There is no Office Policy switch for it: the team decided on one behaviour.
- Like the form check, **it was tried on computer-made pictures only.**
  Handwriting in the trial was a font; real handwriting is harder. Expect the
  list to show most handwritten papers.

Code: `recruitment/name_check.py` (reading and finding), `recruitment/name_gate.py`
(the question, the record, the reviewer's note), tests in
`recruitment/tests/test_name_check.py`. The trial is beside the others, outside
the repository (`form-check-feasibility`: `make_name_samples.py`,
`results7-name-check-trial.txt`).

## Still worth doing when someone can

About 20 real pictures, with **no personal data** (print the blank forms),
tried with `manage.py form_check`:

- the blank PDS and WES printed, then photographed with two or three different
  phones, in good light and in poor light, straight and at an angle;
- the same pages scanned on an office scanner or with a phone scanner app;
- a real 2017 PDS (blank), scanned and photographed.

## Build rounds

Each round is one commit, with quick tests and a browser check, as before.
No round is started until the team says go.

| Round | What is built |
|---|---|
| **9A — The checker** (built 6 December 2026) | A service that takes a file and returns one of the answers above. Typed PDFs first, then pictures through Tesseract (straighten, read the top and bottom strips, vote on the year). A setting for the Tesseract command; when the program is missing, typed PDFs are still checked and pictures get the answer "not checked". Tests run without Tesseract by standing in for the reader; a few real-reader tests run only where it is installed. `AGENTS.md` and README: Tesseract added to the stack. |
| **9B — The applicant side** (built 6 December 2026) | The answer on each slot at upload, the refusal messages in English and Filipino, the gate at Submit, the four-page check, the same check on resubmission and on reused documents. The old-form warning becomes the "Old form" refusal. |
| **9C — The office side** (built 6 December 2026) | The Office Policy choice, the note on the document at screening, the audit entries for refused uploads and for policy changes, the admin view. |
| **9D — Proving, the server, the guides** (built 6 December 2026) | No real pictures could be had, so: a second, harder set of computer-made pictures, three small changes to the checker, the final numbers above, and a watch on refused uploads in the office's first weeks. The server set-up script installs Tesseract. Guides: applicant steps, screening, installation (the extra program), operations, the first-week checklist. |
| **11 — The name check** (built 7 December 2026) | Every document: is the applicant's own name on it? Never a refusal. One question before Submit about the documents the name was not read on, the tick in the audit log, a "Name check" line and a "Look at these first" notice at screening. See the Round 11 section. |

## Limits to tell IT plainly

- Only the PDS and the WES are checked.
- The check confirms the form, not its contents, signature or photo.
- A clear picture is needed. With the policy on "Refuse", an applicant whose
  camera cannot produce a readable picture must use a typed PDF, a scanner, or
  ask the HR office for help. With "Accept and mark", they are let through and
  the reviewer decides.
- A reader can be fooled on purpose (for example, a page that only carries the
  form's heading). The check stops honest mistakes and lazy uploads; screening
  remains the real review.
- Uploads to these two slots take a few seconds longer. Since Round 11 every
  picture is also read for the applicant's name, so every picture upload takes a
  few seconds longer.
- The name check (Round 11) never refuses a file and cannot prove whose a
  document is. It asks the applicant once and points the reviewer at the file.
- **The picture reading was tested on computer-made pictures only, never on a
  real phone photo.** The office should watch the refused uploads in its first
  weeks (First-Week Checklist).
- A photo of pages 2 to 4 of the PDS must show the bottom edge of the page:
  that is where those pages say what they are. A typed PDF is read exactly and
  is the surest way to send the form.

## Questions for IT

1. Is it right that only the PDS and the WES are checked?
2. May Tesseract OCR be installed on the office's server?
3. When a picture cannot be read, should the portal refuse it (the starting
   value) or accept it and mark it for the reviewer?
4. Should a PDS with fewer than four pages be refused at Submit?
