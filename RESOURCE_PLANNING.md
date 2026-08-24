# Manpower & Resource Planning — setup and use

Pulls **assignments** and **requests** out of Procore Resource Planning (the tool
formerly called Workforce Planning), shows who is on which job week by week,
builds a manpower-loading workbook in Excel, and pushes the changes a PM makes in
that workbook back to Procore.

```
Procore Resource Planning ──pull──► app ──► Excel workbook (7 sheets)
                                     ▲                    │ PM plans in Excel
                                     │                    ▼
        Procore  ◄──confirmed push── review ◄──stage── Push-Back sheet
```

Open it at **http://127.0.0.1:8770/manpower** (top nav → **Manpower**).

> Planning figures are **drafts**. A push writes to Procore Resource Planning —
> the company's record of who is where — so the change set needs a PM's or the
> Construction Manager's eye before it goes.

---

## 1. Getting the data in

There are two paths, and the workbook is identical either way. Start with
whichever is available.

### A. Drop in an export (works today, no API access needed)

1. In Procore, open **Resource Planning → Assignments** (then **Requests**).
2. Filter to the window you care about and **export the list** to Excel/CSV.
3. On the Manpower page, **Or drop in a Procore export** → choose the file → say
   whether the rows are Assignments or Requests → **Import**.

Re-importing a refreshed export **updates** rows rather than duplicating them
(matched on Procore's row id, or failing that on job + person + start date). The
export is also where the **people list** comes from in this mode, so the
workbook's Person dropdown fills in from the names it sees.

> **One limit of export-only mode:** Procore keys people by **person id**, and a
> list export usually doesn't carry one. So you can push date, hours, allocation,
> status, workers and notes changes, but a **reassignment** (putting a different
> name on a row) is blocked with an explanation until the people have been pulled
> from the API. The app blocks it deliberately rather than sending the status
> change without the person — half a reassignment is worse than none.

Column headings are matched case-insensitively against
`procore_resource_planning` in `app/ingest/column_maps.py`; add header variants
in `data/column_maps.json` if your export names them differently — no code
change. A sample of the expected shape is `samples/procore_resource_planning.csv`.

### B. Live pull from the API

Uses the **same Data Connection service account** as the timecard/daily-log pull
— no second set of credentials. If **Connect Procore** already works, the
credential half is done.

1. In Procore, make sure the Data Connection app is installed on the IPH company
   **with access to Resource Planning**, and that the service account can see the
   projects you plan (same requirement as `PROCORE_SETUP.md` step 6).
2. On the Manpower page open **Connection & endpoints** → **Discover endpoints**.
3. **Pull assignments & requests** with the date window you want.

#### Why there's a "discover" step

Procore's Resource Planning API reference sits behind their partner /
approved-integration login (`wfp-quickconnect.readme.io`), so the exact paths and
field names **for this tenant** can't be taken from public documentation. Rather
than hardcode a guess, the app:

* keeps a list of **candidate** paths per entity (`ENDPOINT_CANDIDATES` in
  `app/ingest/resource_planning.py`),
* **probes** them read-only against IPH's tenant and remembers what answered, and
* accepts a **manual override** per entity.

The endpoint table shows which paths are `confirmed` (answered a live probe),
`manual` (typed in by a person), or `unconfirmed`. **A path Procore gives you,
pasted into the override box, beats everything else** — that is the intended
end state once IPH has the Resource Planning API docs from Procore.

A push will **refuse rather than guess**: with no confirmed endpoint it reports
what's missing instead of POSTing at a URL that might be someone else's data.

#### Checking the field mapping on the first pull

The first row of every pull is written to
`%LOCALAPPDATA%\IPH\TM_Billing\rp_sample_<entity>.json`. Open it after the first
pull and confirm the fields landed where expected. Field names are read through a
candidate list (`FIELD_KEYS`), so most naming differences are already covered; if
something is blank, add the tenant's key to that list. Outgoing (write) field
names are overridable at runtime — see `set_push_field()` — for the same reason.

Endpoint map and overrides live in
`%LOCALAPPDATA%\IPH\TM_Billing\procore_rp_endpoints.json` (local to the machine,
never in the synced folder).

---

## 2. The workbook

**Download manpower workbook** honours whatever filter is set on the page
(person, job, trade, type, date window), so you can hand one trade or one job to
one person.

| Sheet | What it's for |
|---|---|
| **Summary** | Headline numbers — bodies still needed, double-bookings, peak week — and how to use the file |
| **Assignments** | Every assignment and request, one row each. Filter it, sort it, or drop your own PivotTable on it |
| **By Person** | Hours each person is committed to, per week. Red = booked past a full week (double-booked) |
| **By Project** | Hours of crew each job draws, per week |
| **Manpower Loading** | **Bodies** per job per week, then the same by trade — the loading curve shape |
| **Requests** | Unfilled requests, soonest first — the find-a-body list |
| **Push-Back** | The only editable sheet. Edit here, upload, review, push |
| Lists | Hidden — the dropdown sources for Push-Back |

Sorting "by person" and "by job" is live in Excel: every sheet has header
filters. Weeks start Monday, weekends are excluded unless a row's working-day
pattern says otherwise (a 6-10s shutdown crew loads 60 hrs, not 50).

**A request loads as the bodies it asks for.** A request for 3 journeymen at 8
hrs/day loads 120 hrs a week, because that is manpower the job needs and doesn't
have. That's what makes the loading curve honest.

---

## 3. Saying what a job needs — crew needs → individual requests

**Manpower → Crew needs**. Say it the way you'd say it out loud:

> under 25-118 I need 3 plumbers from Sep 2, another 3 from Sep 9, plus
> 4 pipefitters from Sep 9, and they all go to Dec 12

That's three lines and ten bodies. Pick the job, set the finish date once (or a
duration), then one line per need: how many, what trade, starting when. A
per-line end date overrides the shared one.

**Each body becomes its own request row.** Ten requests, `workers = 1` each — not
one row saying "10 wanted". That's deliberate: a request is filled one person at
a time on the assignments side, and a single row asking for ten can't be
half-matched to a name. Every row carries the line it came from in its note
(`Crew need 2: 3 × Journeyman Plumber from 2026-09-09`) so a batch stays
identifiable.

From there they behave like any other request: they show on the requests list and
in the loading curve as bodies the job needs and hasn't got, and you fill them
from **Unassigned → Quick assign**. Filling one marks it Filled and stops it
loading the job, because the assignment created to fill it now carries that load.

They are staged like everything else — review and confirm before anything reaches
Procore.

---

## 4. Shifts and rotations (14/7)

A working week is a Mon–Sun pattern. A **shift rotation** is not: 14-on/7-off is a
21-day cycle that drifts through the week, so it gets its own mode.

* Set **Shift → Rotation** on a crew need, or on a quick assign, and give days
  on / days off.
* The **cycle anchor** is the first day ON. Leave it blank to anchor on the start
  date. **Staggering two crews is what the anchor is for**: give crew B an anchor
  one shift later than crew A and they alternate instead of piling up. (With 14/7
  each crew works two weeks in three, so two crews genuinely overlap some weeks —
  that's the arithmetic, not a bug.)
* Filling a rotation request **inherits** the rotation and its hours, so a body
  put on a 14/7 12-hour shutdown crew works 14/7 12s without re-entering it.
  Choosing a shift explicitly on the assign form overrides that.

### Assigned but not working

This is the part a weekly hours grid gets wrong. A hand on the off half of a
rotation books no hours — which looks exactly like nobody having booked him. So
the app separates two different ideas:

| | Books hours | Available to send elsewhere |
|---|---|---|
| **On shift** | yes | no |
| **Assigned but off** (rotation off) | no | **no** — he's committed |
| **Free** | no | yes |

Rotation-off days count as **committed** everywhere: a 14/7 crew never shows up
on **Unassigned** offering seven spare days a cycle. The gaps table shows an
**Off-shift** column beside the working days so the difference is visible rather
than implied.

**Manpower → Shift board** is the day-by-day view: ● working, ○ assigned but not
working, · free, per person, with daily totals of who is on and who is resting.
Hover a cell for the job. Rotation crews sort to the top.

The workbook carries a **Shift** column on the Assignments and Requests sheets so
the exported picture isn't misleading. The Push-Back sheet deliberately has no
shift field — a round-trip therefore cannot lose or scramble a rotation.

---

## 5. Changing the plan and pushing it back

1. Open the workbook's **Push-Back** sheet.
2. Edit the white columns: Person, Job Title, Group, Status, Start, End, Hrs/Day,
   % Alloc, Workers, Notes.
   * **Leave Row ID alone** — it's how each row is matched on the way back.
   * The grey identity columns are locked (no password; it's guard rails, not
     security). Sorting and filtering still work.
   * Type `skip` in **Action** to leave a row out entirely.
   * **New manpower need?** Use a blank row at the bottom. Give it at least a
     Job # (or Procore Project ID), a Person **or** a Job Title, and a Start
     date. Leave Row ID blank — blank means "new".
3. Save, then on the Manpower page → **Upload the edited workbook** →
   **Stage changes for review**. This changes **nothing** in Procore.
4. The **Review** page shows every row that would be sent, field by field
   (`was → now`) and the exact JSON payload. Rows that can't be sent are listed
   separately with the reason.
5. Untick anything you don't want, tick the authorisation box, **Push**.

Or **Discard staged edits** — reverts the changed fields to what Procore last
told us and deletes new rows that were never sent. Your local workbook file is
untouched.

### What the push will and won't do

* **Never deletes** anything in Procore. Creates and updates only.
* On an update, only the fields you actually changed are sent — a push can't
  clobber a field nobody touched.
* Every attempt, dry run included, is recorded in `assignment_pushes`
  (visible as **Push history** on the review page): endpoint, payload, response,
  who authorised it, when.
* A pull **holds back** rows with unpushed local edits rather than overwriting
  them — a scheduled sync can't silently bin someone's plan. The pull message
  says how many were held.
* Validation happens at staging, not at Procore: end-before-start, hours outside
  0–24, allocation outside 0–100, a new row with no project, or a person who
  isn't in Resource Planning all get flagged with a row number before anything
  is sent.

---

## 6. Personal information

The people table deliberately holds only what manpower planning needs: name,
employee number, job title, group, status, and a daily-hours capacity. No contact
details, no pay, no performance or medical data (BC PIPA — collect only what the
purpose requires). Don't widen it without a reason.

---

## 7. Things to verify on first real use

- [ ] Endpoint discovery confirms at least `assignments` (and `requests`), or the
      paths are pasted in from Procore's docs.
- [ ] `rp_sample_assignments.json` shows the fields landing where expected —
      especially person, project, status and the date fields.
- [ ] Outgoing field names (`PUSH_FIELDS`) match what the tenant accepts. Test
      with **one** low-stakes row first and read the response in Push history.
- [ ] Job numbers in Procore Resource Planning line up with local project
      numbers, or the projects carry the right **Procore project id** — that's
      what links a row to a local job.
- [ ] Hours/day and % allocation come through as you expect; they drive the whole
      loading curve.

Related: `PROCORE_SETUP.md` (credentials and the service account),
`README.md` (the rest of the app).
