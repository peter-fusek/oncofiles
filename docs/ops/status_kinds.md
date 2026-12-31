# Operator status kinds

A reference of the job kinds an operator sees in two places:

- the `kind` field in the answer of `curated_reocr_status`;
- the `kind` of each entry in the `jobs_active` block of operator `/readiness`.

The code is the source of truth: `src/oncofiles/tools/curated.py`. Every kind
below is set there, and `STATUS_KINDS` in that file is the one list of them
(a test fails when this page or a job record names a kind outside it). If this page and the code disagree, the code is right and
this page needs a fix.

## Where a kind shows up

Running work lives in three in-memory registries in `curated.py`: `_runs`,
`_reocr_jobs` and `_restoring`. Each keeps one record per patient.

`jobs_active` lists every record whose state is `running`, from all three
registries. An entry has `kind`, `started_at`, `writes` and `docs` (a count,
or null when the record does not say). It never has a patient id, a slug, a
document id or a file name. The block also has `count` and
`write_capable_count`. The public `/readiness` answer does not carry it.

`curated_reocr_status` answers for one patient and accepts every kind on this
page (any other kind: `unknown kind`, with the list). A background job kind is
read from `_reocr_jobs` and stored `curated_runs` rows of the triggers `reocr`,
`reread` and `dry_report`; a restore / confirm kind from `_restoring`;
`curated_run` from `_runs` (state, trigger and start only: the report comes
from `curated_folder_status`). Each registry keeps one record per patient, so
a finished record that a newer job of another kind replaced is kept per kind
in memory (#1311): asking for its kind returns it with `superseded_by` (the
kind, state and start of the job that replaced it). That is how `auto_lab`
answers after the automatic stage's `auto_clinical` job took its place.

## How to read the tables

- **Started by**: the tool, route or loop that starts a job of this kind.
- **Dry or write-capable**: a kind is dry when it is in the set
  `_NO_WRITE_KINDS`. Every other kind is write-capable. This is the `writes`
  flag in `jobs_active`.
- **Counts in `run_active()`**: `run_active()` is what `/health` reports as
  `curated_run_active`. While it is true, the CI deploy job waits.
- **Patient lock**: whether the job holds `patient_lock(pid)` while it works.
- **Result**: where an operator reads the outcome.

The kind decides, not the `dry_run` argument. A `reocr` or `reread` job
started with `dry_run=true` writes nothing, but its kind is not in
`_NO_WRITE_KINDS`. It still counts in `run_active()` and a deploy waits for it.
The same holds for a dry curated run and for a dry `restore` or `promote`.

The two middle columns always agree: `run_active()` counts exactly the running
write-capable work.

## Curated run

Registry `_runs`. Its records carry no `kind` field. `jobs_active()` reports
each running one as `curated_run`.

| Kind | Started by | Dry or write-capable | Counts in `run_active()` | Patient lock | Result |
|---|---|---|---|---|---|
| `curated_run` | `curated_folder_run`; the admin dashboard route `POST /api/admin/curated/run`; the curated loop (continuous mode and the nightly sweep) | write-capable | yes | yes | `curated_folder_status` (CLI: `--status run`): the running state, else the last finished run with its report |

## Background jobs

Registry `_reocr_jobs`. One job per patient at a time: a new one is not
started while a curated run or another job of that patient is running. The
registry keeps only the patient's latest record, so the next job replaces it.

| Kind | Started by | Dry or write-capable | Counts in `run_active()` | Patient lock | Result |
|---|---|---|---|---|---|
| `reocr` | `curated_reocr`; the admin dashboard route `POST /api/admin/reocr` | write-capable | yes | yes | `curated_reocr_status`. After a restart its stored `curated_runs` row answers, when that is the patient's newest `reocr` or `reread` row |
| `reread` | `curated_reread_verify`; the admin dashboard route `POST /api/admin/reread` | write-capable | yes | yes | Same as `reocr` |
| `reocr_compare` | `curated_reocr_compare` | dry | no | no | `curated_reocr_status`, in memory only. Nothing is stored |
| `llm_shadow` | `curated_llm_extract_preview` | dry | no | no | `curated_reocr_status`. A finished job also leaves a stored report (a `curated_runs` row, trigger `dry_report`). It answers after a restart when the status is asked for this kind |
| `clinical_preview` | `curated_clinical_extract_preview`; `curated_clinical_extract` with `dry_run=true` | dry | no | no | Same as `llm_shadow` |
| `clinical_extract` | `curated_clinical_extract` with `dry_run=false` | write-capable | yes | yes | `curated_reocr_status` while the record is in memory. Also a `curated_runs` row (trigger `clinical`) and one `activity_log` row. The status tool does not read that row back after a restart |
| `clinical_retract` | `curated_clinical_retract` with `dry_run=false` | write-capable | yes | yes | The tool's own answer: the call waits for the retract. One `activity_log` row after the retract |
| `lab_preview` | `curated_lab_extract` with `dry_run=true` | dry | no | no | Same as `llm_shadow` |
| `lab_extract` | `curated_lab_extract` with `dry_run=false` (refused unless `LLM_LAB_WRITE_ENABLED=true`) | write-capable | yes | yes | Same as `clinical_extract`, with row trigger `lab` |
| `lab_retract` | `curated_lab_retract` with `dry_run=false` | write-capable | yes | yes | Same as `clinical_retract` |
| `auto_lab` | No tool. The automatic post-filing extraction (`auto_extract_pass`), lab stage | write-capable | yes | yes | `curated_reocr_status` while the record is in memory. Also a `curated_runs` row (trigger `lab`), one `activity_log` row tagged `auto`, and a stored outcome per document (`_auto_record`) |
| `auto_clinical` | No tool. The automatic post-filing extraction (`auto_extract_pass`), clinical stage | write-capable | yes | yes | Same as `auto_lab`, with row trigger `clinical` |
| `extraction_scorecard` | `curated_extraction_scorecard` | dry | no | no | `curated_reocr_status` while the record is in memory. The stored summary (a `curated_runs` row, trigger `scorecard`) with `curated_scorecard_report` |
| `classify_scorecard` | `curated_classify_scorecard` | dry | no | no | Same as `extraction_scorecard` |
| `chat_scorecard` | `curated_chat_scorecard` | dry | no | no | Same as `extraction_scorecard` |
| `video_audio` | `curated_video_audio` with `dry_run=false` (refused while local speech-to-text is off) | write-capable | yes | yes | `curated_reocr_status` while the record is in memory (no `curated_runs` row). One `activity_log` row when it ends |
| `exercise_preview` | `curated_exercise_extract_preview`; `curated_exercise_extract` with `dry_run=true` | dry | no | no | `curated_reocr_status`, in memory only. Nothing is stored |
| `exercise_extract` | `curated_exercise_extract` with `dry_run=false` | write-capable | yes | yes | `curated_reocr_status` while the record is in memory. One `activity_log` row when it ends |
| `admin_preview` | `curated_admin_extract_preview`; `curated_admin_extract` with `dry_run=true` | dry | no | no | `curated_reocr_status`, in memory only. Nothing is stored |
| `admin_extract` | `curated_admin_extract` with `dry_run=false`: stores suggestions for the dashboard card, never an event of the record | write-capable | yes | yes | `curated_reocr_status` while the record is in memory. One `activity_log` row when it ends |

A retract with `dry_run=true` registers no job. It answers at once and has no
kind. The same holds for `curated_video_audio` with `dry_run=true`: it reads
only sidecars and answers at once. A real retract keeps its record only while the call runs. Then the
patient's previous record is put back, or the slot is emptied when there was
none.

## Restore and confirm slots

Registry `_restoring`. Every running record counts in `run_active()`, and
`jobs_active()` reports `writes: true` for each, also for a dry `restore` or
`promote`. This work runs inside the call that started it, so the caller gets
the result directly.

| Kind | Started by | Dry or write-capable | Counts in `run_active()` | Patient lock | Result |
|---|---|---|---|---|---|
| `restore` | `curated_restore_sidecar` | write-capable | yes | yes | The tool's own answer. A real run that restored or failed leaves one `activity_log` row |
| `promote` | `curated_promote_candidates` | write-capable | yes | yes | The tool's own answer. A real run that got to its documents leaves one `activity_log` row |
| `confirm_review` | The dashboard route `POST /api/curated/confirm-review` (`confirm_review_for`) | write-capable | yes | yes | The route's answer. An attempt that reached Drive leaves one `activity_log` row |
| `confirm_inbox_review` | The dashboard route `POST /api/curated/confirm-inbox-review` (`confirm_inbox_review_for`) | write-capable | yes | yes | The route's answer. An attempt that reached Drive leaves one `activity_log` row |
| `fact_review_journal` | `drain_fact_review_outbox`: after `verify_fact`, `unverify_fact`, `correct_fact` or `confirm_lesion_link`; the curated loop's idle pass; a real `curated_fact_review_backfill` | write-capable | yes | yes, while it writes. With nothing pending it ends before taking the lock | `drive_journal` in the answer of the fact tool, `drain` in the answer of the backfill. Queue counts in `curated_folder_status` (`fact_review_journal`) |

## Notes

### Four names are built at run time

These kinds are not written out as string literals in `curated.py`:

- `clinical_retract` and `lab_retract` come from `f"{family}_retract"` in
  `_retract`. `family` is `clinical` or `lab`.
- `auto_lab` and `auto_clinical` come from `f"auto_{stage}"` in `_auto_job`.
  `stage` is `lab` or `clinical` (`STAGES` in
  `src/oncofiles/auto_extract_loop.py`).

A search of `curated.py` for `"auto_lab"` finds nothing. Search for the
f-string instead.

### What a running job blocks for the same patient

- The curated loop starts no run for the patient while any job other than
  `llm_shadow` or `reocr_compare` runs (`run_block_reason`). So a
  `clinical_preview`, a `lab_preview` or a scorecard holds back that patient's
  filing, although it takes no lock.
- A Drive disconnect, an erasure, a real fact review backfill and the
  automatic extraction do not go ahead while any kind runs, dry ones included
  (`patient_work_reason`).
- The dashboard "Confirm as is" and the fact review journal are held back only
  by write-capable work or a held lock. A dry job does not block them
  (`_confirm_blocked`).

Another patient's work never counts in these three checks.

### Names that are not job kinds

- `unknown`: the label `jobs_active()` uses for a record without a `kind`.
  Every record sets one today. If it ever appears, a job was added without a
  kind.
- `run`: a keyword of the operator CLI only (see below). In `jobs_active` the
  kind is `curated_run`.
- `extraction`, `classification`, `chat`: the kinds of stored scorecard
  reports in `curated_scorecard_report`. The jobs are `extraction_scorecard`,
  `classify_scorecard` and `chat_scorecard`.

## Reading a status from the container

The operator CLI runs inside the app container and talks to the running
server. It never opens the database itself. It reads the operator bearer from
the container environment (`MCP_BEARER_TOKEN`), so nothing secret goes on the
command line.

```sh
docker exec <app container> python -m oncofiles.ops --status <kind> --patient <slug>
```

- `--status <kind>` needs `--patient <slug>`. No tool name is needed: the CLI
  picks the status tool itself. A tool name given together with `--status` is
  ignored.
- `--status run` (or `curated_run`) calls `curated_folder_status`. Use it for
  a curated run.
- Any other kind calls `curated_reocr_status` with that `kind`. The answer is
  then only ever about a job of that kind.
- `--run-row-id <n>` together with `--status` reads one stored row by id: a dry
  job report, a `reocr` / `reread` row, or a clinical / lab write row (read as
  `clinical_extract` / `lab_extract`). The id is the `run_row_id` of a job
  whose report was stored; write jobs carry it too.
- A kind is lower-case letters, digits and underscores, starts with a letter
  and has at most forty characters. Anything else is answered with
  `invalid kind`.

The other forms of the same CLI:

```sh
docker exec <app container> python -m oncofiles.ops list
docker exec <app container> python -m oncofiles.ops <tool> --patient <slug> --json '{"dry_run": true}'
```

How to read the answer of `--status <kind>`:

- A record with `"state": "running"`, `"done"` or `"failed"` and no `job`
  field: the patient's latest job in memory is of that kind. A finished one
  has its `report`.
- An answer with a `job` field: a stored row, not a live job. `state` is then
  the row's status, for example `ok`, `partial`, `failed` or `interrupted`. A
  stored dry job report also says `"source": "db"`.
- `"state": "none"`: no job of that kind is known for this patient.
- A `superseded_by` field: the finished job of that kind, kept in memory
  after a newer job of another kind replaced it.
- `"result": "kind_mismatch"`: the patient's latest job is of another kind.
  `found` names that kind, its state and its times, never its report. The CLI
  also prints a note on stderr.

Every kind on this page can answer here. For `restore`, `promote`,
`confirm_review`, `confirm_inbox_review` and `fact_review_journal` the answer
is the in-memory record (or `none` / `kind_mismatch`); their full result is
still where the table says. `--status curated_run` behaves like `--status run`.

To see what runs right now for all patients, read `jobs_active` in the
operator answer of `/readiness`.

## What a deploy does to a dry job

A deploy replaces the server process. The registries are in memory, so every
job record is lost with it.

The CI deploy job waits only while `/health` says `curated_run_active` is
true. That is `run_active()`, and it does not count the dry kinds. So a deploy
does not wait for a dry job and may cut it in the middle. For write-capable
work the deploy job waits, and it fails instead of deploying if the work is
still running at the end of its wait.

A dry job writes no fact and nothing to Drive. After a cut there is nothing to
repair: start the job again.

What is left of a cut job depends on the kind:

- `extraction_scorecard`, `classify_scorecard`, `chat_scorecard`: the job
  inserts its `curated_runs` row (trigger `scorecard`) when it starts. A cut
  leaves that row `running`. When the curated loop next starts, it calls
  `mark_interrupted_curated_runs()` first, and the row becomes `interrupted`.
  An interrupted row has no report and is never the baseline of a later
  comparison. `curated_scorecard_report` called without a `label` lists it,
  with an empty `kind` and `label`. If the curated loop is not
  started, the row stays `running` (see code: `curated_nightly_loop`). The
  sweep is not special to scorecards: it marks every `curated_runs` row that
  is still `running`, whatever its trigger.
- `llm_shadow`, `clinical_preview`, `lab_preview`: the report is stored only
  when the job finishes. A cut job leaves no row. Take care:
  `--status <kind>` then answers with the newest earlier stored report of
  that kind, if there is one (`"source": "db"`). Check its times before
  reading it as the result of the job that was cut.
- `reocr_compare`: it never stores anything. Afterwards its status is `none`,
  or `kind_mismatch` when the patient has a stored `reocr` or `reread` row.

A clean shutdown asks running work to stop (`request_stop()`). A job that sees
this in time stops between documents (the chat scorecard: between questions).
A report or scorecard row it still stores is then marked `partial`. A
`partial` scorecard is not a baseline either. A stored dry job report lists
the documents the job did not reach as `skipped` with the error `stopping`.
