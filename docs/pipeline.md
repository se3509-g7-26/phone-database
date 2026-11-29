# Pipeline — Cellphone Launch Prices and Specifications

## Stages

~~~mermaid
flowchart LR
    Sources[GSMArena, Wikidata, Wikipedia] --> Ingest
    Ingest --> Raw[Landed responses and metadata]
    Raw --> Load --> Store[SQLite source tables]
    Store --> Clean --> Cleaned[SQLite cleaned layer]
    Cleaned --> Validate
    Runner --> Log[Separate SQLite run log]
    Log --> Monitor
    Cleaned --> Monitor
    Ingest --> Inventory[Current entity inventory]
    Inventory --> Monitor
~~~

| Stage | Input | Output and recovery |
| --- | --- | --- |
| `ingest.py` | Public sources and landed metadata | Immutable responses and retrieval metadata, plus a discovery inventory. Interrupted publication can finish on the next ingestion. |
| `load.py` | Landed bodies and sidecars from all three sources | M2 source tables and quarantine in `data/phones.db`. Rebuild from the landed files. |
| `clean.py` | M2 tables and versioned CSV mappings | M3 tables and views, rebuilt in one transaction from all available observations. |
| `validate.py` | M2 and M3 tables, run clock and previous volume | STOP, WARN, INFO and PASS lines in the validation step record. A STOP yields a nonzero exit. |
| `monitor.py` | Run log, main database and discovery inventory | Four independent checks. Both databases are opened read-only. |

## Design

**Ingestion and catch-up.** GSMArena has no modification cursor. Each daily run scans the current brand listings and paginated catalog. The complete listing is the discovery overlap, so a model still listed after a missed run can enter the queue regardless of age. Unseen or renamed URLs come first, followed by the oldest retrievals. Each completed fetch advances its checkpoint in landed metadata. Discovery is capped at 600 catalog pages and fails if it cannot finish. Up to 1,250 model pages are fetched, and the backlog stays eligible for subsequent runs. At the previous catalog size of 14,877 phones, the daily rotation takes 12 days, leaving two days of slack in the 14-day freshness window. Requests use at least the eight-second delay documented in M1.

Wikidata re-reads every result page for the GSMArena ID property, ordered by item, ID and article, with a cap of 20 pages of 500 rows each by default. Wikipedia re-reads the current revision of every linked English title, 25 at a time, with a 5,000-title cap. Full re-enumeration provides overlap across the available results. Missing Wikipedia titles are recorded as unavailable. The ingester publishes each complete response pair as it goes and can repair interrupted publication on its next invocation. It reads `PHONE_DATA_USER_AGENT`, including the existing local `.env` fallback.

**Delay evidence and source memory.** Each landed file records when it was retrieved, and every M2 row carries that time. `scripts/m5_evidence.py` compares it with the time the record describes. The table below comes from the M1 capture (15,565 landed responses, 9–11 October 2026), measured on a fresh `--skip-ingest` build:

| Source | What the record describes | Measure | Result |
| --- | --- | --- | --- |
| GSMArena | announcement date (day or month precision) | landed date minus announcement | n=12,346; min 1.0 d; median 3,629.0 d; p90 6,490.0 d; max 9,382.0 d; 2,379 with year or quarter only; 152 not announced or expected; 0 announced after landing |
| GSMArena | catalog additions: the 500 highest model IDs (IDs 14494–15001) | announcement age at landing | 182 within 90 days; 18 more than a year old |
| GSMArena | release status | pages that describe a future event and will be revised | 10 "Coming soon" or "Rumored"; 12 with an expected release date |
| Wikipedia | current revision timestamp | landed time minus revision time | n=1,806; min 0.2 d; median 103.3 d; p90 577.0 d; max 5,851.8 d; 49 of 1806 revised within 36 h before landing |
| Wikidata | nothing: the SPARQL result has no record timestamp | — | 2,539 items; delay cannot be measured |

What this means for the overlap:

- **GSMArena records arrive late, and a time cutoff would lose them.** 18 of the 500 most recently added catalog IDs describe phones announced more than a year before they were landed. A run that asked for "models announced since the last run" would miss them, and so would a cursor on the highest model ID seen, because the catalog also changes pages it already has. So each run lists the whole catalog (364 listing pages at the current size), and the listing itself is the overlap.
- **GSMArena revises earlier values.** Pages that say "Coming soon" or carry an expected release date will change when the phone ships, and prices and statuses change without a new model ID. The model refresh therefore re-reads every known page within the 14-day rotation instead of fetching each page once.
- **Wikipedia is revised continuously.** The median current revision was months old at retrieval, but a small share had been edited within the 36 hours before landing. Every run re-reads the current revision of every linked article, so the overlap is the whole linked set. The 36-hour source window matches one missed daily run plus jitter.
- **Wikidata has no record time.** The SPARQL result has no timestamp, so its delay cannot be measured. Each run re-reads every result page, which makes the overlap the whole result.

Revision age is how long the observed revision had existed when it was retrieved, not how late an edit reached us. GSMArena delays use the announced day, or the first day of the announced month. Models announced only by year or quarter, or not announced yet, are counted separately.

These endpoints expose the current catalog, claims and article revisions. An outage of any length can lose versions that appear and disappear between polls, and there is no guaranteed window for recovering those versions. The ingester reports a source retrieval gap after 36 hours. After a missed run, compare recoverable entity counts before and after. The missed acquisition slots stay empty, and the monitor keeps them visible in its seven-day completeness window.

**Loading and version order.** Load reprocesses the landed files in one transaction. File hashes and metadata are verified against the manifest, stable keys are preserved and dependencies load parent first. The guarded upserts prefer the greatest `retrieved_at`, breaking ties by the relative source path. An older landing can add history while the newer row remains current. At eight seconds per request, 1,250 model pages alone take about 2 hours 47 minutes. Revisit loading if a full load exceeds 90 minutes or approaches the monitor’s grace period.

*How long the full reload takes now.* Measured from `pipeline_run` on Onur Atıcı’s laptop (Windows 11, Python 3.14, SQLite 3.50) with all 15,565 M1 responses, using `scripts/verify_m5.py`:

| Step | Two builds, files already read once ([evidence](m5/fresh-build.json)) | First build right after extracting the archive |
| --- | --- | --- |
| `load.py` | 134.4 / 132.2 s | 839.3 s |
| `clean.py` | 26.6 / 24.6 s | 24.5 s |
| `validate.py` | 5.2 / 4.9 s | 4.8 s |

The first build reads every landed file for the first time, and on this laptop the antivirus scans each file as it is opened. The scheduled machine reads mostly files it has read before, so the second column is the usual case.

*When it stops being acceptable.* A scheduled run lands at most about 1,700 responses: the brand index, 364 catalog pages, up to 1,250 model pages, about 6 Wikidata pages and about 73 Wikipedia batches. Load time grows roughly linearly with the number of landed files, about 8.6 ms per file here. At that rate the 90-minute limit is reached at about 630,000 files, which is roughly 360 days of daily runs. The archive (655 MB for the M1 capture; GSMArena pages average 38 KB) grows by about 80 MB a day at full budget, about 29 GB a year. Disk space will become a problem before load time does. Before either limit, loading should switch to processing only files that are not yet in `raw_file`, keeping the guarded upserts so the newest version still wins.

**Cleaning and validation.** Cleaning rebuilds over all available history. Flags may change as source history or mappings change. The M3 STOP checks are retained. Relative model coverage, known missing fields, ambiguous prices, multi-QID mappings and the lack of verified MSRP remain visible as INFO because they are known properties of this data. Freshness compares source retrievals with the UTC run clock. For online runs, zero newly loaded response rows or at least ten times the median of up to 14 prior successful scheduled runs raises a volume WARN. Offline rebuilds show freshness and volume as INFO because they use a fixed archive.

*Why these checks are INFO.* In M3 every non-STOP check was a WARN. A daily run would then warn every day about the same known facts, and a warning that is always on stops being read. Each check below was moved to INFO for a stated reason, and each has something else that still catches the failure it was meant to catch. The values are from the M3 and M4 validation on the full M1 data ([M3](m3/validate.txt), [M4](m4/validate.txt)).

| Check | M3 | M5 | Last value | Why INFO | What still catches a real problem |
| --- | --- | --- | --- | --- | --- |
| numeric missing share per catalog field ≤30% | WARN | INFO | price 33.5%, internalmemory 59.0% | GSMArena has no price for many older or unreleased models, and M3 accepts only one explicit storage/RAM pair. Both shares are properties of the source and of a deliberate M3 rule, so they are over 30% on every run. | The detail line prints each share, so a jump is visible. Broken parsing that leaves flags and values out of step is the STOP `flags agree with cleaned values`. |
| numeric missing share per entity ≤30% | WARN | INFO | 4,717 models | Same causes as above, counted per model: feature phones, watches and announced-only models list few numeric fields. | As above; the count is printed on every run. |
| resolved entities covered in latest snapshot window | WARN | INFO | 0 outside 30 days (M3) | The window is anchored on the newest landed page, not the clock. Once scheduled runs land new pages, the M1 pages from October fall outside 30 days until the 12-day rotation has re-read them, which is expected and not an error. | The monitor's freshness check against the clock (14 days for GSMArena, 36 hours for Wikimedia) gives exit 1, and the online `source freshness from pipeline clock` check is a WARN. |
| price strings have one interpretable amount | WARN | INFO | 460 current price cells | These cells list several prices or variants. M3 decided not to choose one, so they stay unresolved by design. | Analysis uses only the `ok` and conversion flags, so these cells never enter a result. The count is printed on every run. |
| model to Wikidata identity unambiguous | WARN | INFO | 24 models with several QIDs | Some Wikidata items describe a family or a regional variant. M2 keeps the link many-to-many on purpose rather than merging. | `phone_item_link` keeps every observed link; the foreign-key and STRICT checks are STOP. |
| launch MSRP evidence available | WARN | INFO | always false | No source gives a verified launch price, market and configuration. This is a limit of the project, not something a run can fix. | The README, cleaning report and EDA report all say catalog prices are not launch MSRP. |
| source freshness from pipeline clock | — | WARN online, INFO offline | — | New in M5. An offline rebuild uses the fixed M1 archive, which is older than 36 hours by definition. | Online runs keep it as a WARN, and the monitor checks freshness independently. |
| volume of newly loaded raw-response rows | — | WARN online, INFO offline | — | New in M5. An offline rebuild lands nothing, so zero new rows is expected. | Online runs keep it as a WARN, for zero rows or at least ten times the rolling median. |

Every STOP check from M3 is unchanged and still gives a nonzero exit.

## Operations

Run from the repository root after installing `requirements.txt` in the project virtual environment.

~~~powershell
$python = '.\.venv\Scripts\python.exe'
& $python src/run_pipeline.py
& $python src/run_pipeline.py --skip-ingest
& $python src/run_pipeline.py --skip-ingest --run-time 2026-11-28T08:10Z
& $python src/monitor.py
~~~

The runner supplies the UTC clock to subprocesses through `PHONE_PIPELINE_TIME`. Load and clean use landed timestamps for versioning and cleaning. Offline `--run-time` sets the validation clock while rebuilding from all landed data. Repeat the offline command after changing mappings or adding historical landings. For an independent build, use `--db tmp/m5-fresh/phones.db --log tmp/m5-fresh/pipeline_log.db`.

Exit 0 means all selected stages succeeded. The runner returns the first failed stage’s code. Exit 2 can indicate missing ingestion configuration or invalid arguments. Exit 75 means another run holds a lock. Exit 124 means a timeout. The run log is `data/pipeline_log.db` and Task Scheduler redirects output to `logs/pipeline.log` and `logs/monitor.log`. A forced kill can leave a stale lock. Check its PID and confirm the runner and child have stopped before removing it.

The runner and the monitor write their output as UTF-8. Redirected output on Windows otherwise uses the ANSI code page, and the first rupee sign from `clean.py` or arrow in the monitor's gap detail made `print()` fail. Each step's row is written to the run log before its output is echoed.

### Windows schedule

The exported definitions from Oğuzhan Karacan’s `Surface` are in [task_scheduler.xml](../ops/task_scheduler.xml) and [monitor_task_scheduler.xml](../ops/monitor_task_scheduler.xml). The daily pipeline slot is 02:10 and the monitor slot is 11:10, both Europe/Istanbul. The tasks use the local account and can run without a logged-in session. Keep the checkout and virtual environment available locally, and use the ignored `.env` if Task Scheduler cannot see the contact environment variable.

When ready to start scheduled operation, register the tasks for the current Windows identity and checkout location.

~~~powershell
.\ops\install_m5_tasks.ps1 -ExportDefinitions
~~~

The monitor uses a 36-hour success and gap allowance for ordinary daily jitter. It checks seven daily acquisition slots after the nine-hour grace period and reports gaps from the last 14 days. It compares the latest inventory from all three sources against loaded entities. GSMArena entity freshness uses 14 days, and Wikimedia entities use 36 hours. An ALARM gives exit 1, and the output is retained locally.

## Evidence

**Current status.** The definitions were exported and the tasks were removed after the request to defer execution. No scheduled acquisition ran. The full offline rebuild has since been run and verified (below). Earlier M4 measurements are preserved in [the M4 evidence directory](m4/README.md).

**Fresh build, repeatability and the M4 notebook.** `scripts/verify_m5.py` builds the database twice from the landed archive (all 15,565 M1 responses), each time in an empty folder with `run_pipeline.py --skip-ingest --run-time 2026-11-30T09:00Z`. Both runs exited 0. All 14 tables, compared row by row from SQLite's own dump, are identical between the two builds, and the row counts match the M2 load (14,877 phones, 2,566 phone-to-item links, 1,806 Wikipedia revisions). The M4 notebook was then executed with the course's nbconvert command against the fresh build. It ran without error, left the database unchanged, and regenerated byte-identical figures, report and results. The notebook prints the database file's SHA-256, which differs for any rebuilt file, so the committed notebook is restored after the check. Results are in [m5/fresh-build.json](m5/fresh-build.json).

~~~powershell
& $python scripts/verify_m5.py
~~~

**Run log.** The `SUMMARY` query in `scripts/m5_evidence.py` shows the scheduled first and last run, number of runs, Istanbul calendar days, and failed stages by code. The script also prints failure details, per-step latencies and source age measures. Save the measured output after seven consecutive scheduled days.

~~~powershell
& $python src/run_pipeline.py --skip-ingest
& $python scripts/run_m4_eda.py
& $python -m unittest discover -s tests -v
& $python scripts/m5_evidence.py
~~~

**Missed-run demonstration.** After establishing an actual baseline, leave the monitor enabled and disable the pipeline across two daily slots. Save the monitor’s gap and completeness output before re-enabling the pipeline. Save the next scheduled ingest’s GSMArena before-and-after completeness lines and the next monitor output. If the backlog exceeds a batch, capture its decline across subsequent runs. Preserve the missed slots in the evidence and allow seven consecutive days after the interruption. This demonstration remains pending.

**Failure drills.** [The offline suite](../tests/test_pipeline.py) uses disposable landings, databases and logs. Its fixture rows are kept separate from the real schedule log. Six drills, with what each injects, what it must show and where the result is recorded:

| Drill | Injected | Expected | Observed | Record |
| --- | --- | --- | --- | --- |
| Source configuration missing | Online run with `PHONE_DATA_USER_AGENT` empty | Exit 2; one log row, ingest with code 2; no database created | As expected | `test_missing_source_contact_stops_at_ingest` |
| A step fails | Broken Wikidata JSON (`{broken`) landed after a good build | Exit 1; log shows only `src/load.py` with code 1; database bytes unchanged | As expected, on the fixture and on the real archive (SHA-256 identical) | `test_broken_landed_json_rolls_back_load_and_stops`; [drills.json](m5/drills.json) `step_fails` |
| A step hangs | `--timeout 0.001` | Exit 124; `timed out` printed; one log row with code 124 | As expected | `test_hanging_step_timeout_is_logged` |
| Two runs overlap | A second runner while the lock is held | Exit 75; no log rows, no stage attempted | As expected | `test_lock_refuses_a_second_runner_without_log_rows` |
| An old file re-loaded | An older copy of a page, with another name, landed after the newer one | Exit 0; newer name and `retrieved_at` stay current; older copy added as history; a repeat run changes nothing | As expected, on the fixture and on the real archive (GSMArena 13756, snapshots 1 → 2) | `test_backfills_keep_newer_value_and_are_repeatable`; [drills.json](m5/drills.json) `old_file_reloaded` |
| Missed runs and recovery | Synthetic schedule rows three days old and a model missing from the database | Monitor exit 1 with all four ALARMs; after the late model lands, last success passes and missing models fall 1/2 → 0/2 | As expected | `test_monitor_alarms_and_recovery_using_synthetic_schedule` |

A seventh test runs the runner and the monitor with a cp1252 console, the code page Task Scheduler's redirected output uses. On 30 November 2026 the whole suite passed on Windows (56 tests at the time). After the SQL parameter test was added it passed again on macOS with Python 3.12 and SQLite 3.53 (61 tests, [m5/tests.txt](m5/tests.txt)). The missed-run drill on the real schedule, by disabling the pipeline over two slots, is still pending (see below).

Two drills were also run on the real archive with `scripts/m5_drills.py`. It hard-links the 15,565 landed responses into `tmp/m5-drills/raw`, so the real `data/raw` is never written, and uses its own database and run log. Results are in [m5/drills.json](m5/drills.json).

- *An old file re-loaded.* A copy of a real page (GSMArena 13756, landed 2026-10-09 13:12 UTC) was landed again with a time one day earlier and a different `<h1>` name, after the newer page had been loaded. The next run exited 0, the phone kept its newer name and `retrieved_at`, and the older copy was added as a second snapshot (1 → 2).
- *A step that fails.* A broken Wikidata response (`{broken`) was landed. The run log for that run shows one row, `src/load.py` with exit code 1, and nothing after it; the runner printed `FAILED … src/load.py (exit 1)` and exited 1. The database file's SHA-256 was the same before and after.

~~~powershell
& $python scripts/m5_drills.py
~~~

**Tag and submission.** Capture the actual monitor output on tag day. Once the schedule and drills are verified and the team has reviewed and committed its work, push the reviewed `m5` tag and submit the repository URL, run-log database, built phone database and course-permitted raw archive. Scheduled evidence, member contributions and submission are pending.

## Remaining failure modes

Transient changes and deletions between polls may leave no trace. Wikidata results are live, so edits can shift a row across pages mid-scan. A structurally valid but incorrect response can pass parsing. A larger catalog or extended outage can outgrow the rotation window. A laptop that stays off cannot run either task, and the monitor reports the gap when it next runs. The archive and full-load cost grow with each acquisition.
