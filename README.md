# Complaint enrichment pipeline

Reads court complaint PDF links from a Google Sheet, extracts attorney and case data with an LLM, scores each case against an expert witness's specialty, and writes the results back to the same sheet.

For each row:

1. Download the complaint PDF (amlaw HTML wrappers are stripped).
2. Read its text layer, or OCR it with Mistral when the PDF is a scan or the text reader fails on it. A PDF is a scan when fewer than 30% of its pages, and fewer than 10 of them, hold real text: at least 600 visible characters and ordinary English words (court stamps and garbled text layers do not count).
3. Send the text to an LLM with the expert's prompt. It returns the attorneys, a short case name, a summary, the expert fit (`strong_fit`, `possible_fit`, `not_fit`) and an outreach one-liner.
4. For fit cases, look up attorneys whose email is not in the complaint (Perplexity, optional).
5. Export the run: one row per attorney to a new tab in the sheet and a CSV in `output/`.

Rows run in parallel worker threads. The results stay in PostgreSQL until the run is exported at the end.

## Setup

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```
uv sync
cp .env.example .env
```

Fill in `.env`:

| Key | What it is |
|---|---|
| `OPENROUTER_API_KEY` | OpenRouter key. Used for both the extraction model and the Perplexity email lookup. |
| `MISTRAL_API_KEY` | Mistral key, for OCR of scanned PDFs. |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Path to a Google service account key file with the Sheets API enabled. |
| `DATABASE_URL` | PostgreSQL connection string, `postgresql://user:password@127.0.0.1:5433/database`. Holds the cache and the job queue. |
| `SMARTLEAD_API_KEY` | Smartlead API key, only for `smartlead_tool.py`. The rest of the pipeline runs without it. |
| `HUBSPOT_SERVICE_KEY` | HubSpot service key, only for `hubspot_tool.py`. The rest of the pipeline runs without it. |

The program stops at startup if any of the keys above is missing, except `SMARTLEAD_API_KEY` and `HUBSPOT_SERVICE_KEY`: they stay optional so the pipeline runs on a machine that only copies complaints. `smartlead_tool.py copy` and `hubspot_tool.py copy` fail loudly while their key is empty.

**Share every sheet with the service account.** Open the sheet, click Share, and add the `client_email` address from the service account JSON file as an **Editor** (it creates and writes the output tab). Without this, the run stops with a 403 error that names the address.

## Database

The cache and the job queue live in PostgreSQL. Locally it runs in Docker on port 5433:

```
docker compose up -d db          # start it; it restarts with Docker unless stopped
uv run python db_tool.py init    # create the five tables; safe to run again
```

`db_tool.py init` reads `DATABASE_URL` from `.env` and applies `enrichment/schema.sql`. `docker-compose.yml` takes `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` from the same `.env`, so the two must agree. The data lives in the `pgdata` Docker volume; `docker compose down -v` deletes it.

`db_tool.py limits` shows the monthly alert and stop amounts and what this month has spent. `db_tool.py limits --alert 1600 --stop 2000` sets both (both are needed) and prints the old and the new amounts. `db_tool.py limits --clear-unresolved` counts a reservation whose cost could not be recorded and releases it. See [Monthly spending stop](#monthly-spending-stop).

Every run also records what happened to each complaint in `job_steps`: one row per finished step (`cache`, `download`, `native_text`, `ocr`, `extract`, `email_lookup`) with its start, duration, cost, status and a short detail. A step row is written when the step ends, not when the row ends, so a run whose process is killed still shows what it already paid for. The detail never holds an attorney name, an email address or a prompt. The `extract` and `email_lookup` steps also record which AI provider answered and how many tokens it took. After updating the code, run `db_tool.py init` once: it adds the `job_steps` table, the `jobs.attempts` column and the provider and token columns to a database made by an earlier version and keeps every existing run and job.

## Smartlead history (read only)

`smartlead_tool.py` copies Smartlead's campaigns, lead categories, campaign leads and sent emails into the same PostgreSQL database. It only reads: every request is a `GET` on one of four allow-listed paths, a redirect is refused, and the API key is never printed. Smartlead is never sent anything.

Copy everything, only some campaigns, or read finished campaigns again:

```
uv run python smartlead_tool.py copy
uv run python smartlead_tool.py copy --campaign 123 --campaign 456
uv run python smartlead_tool.py copy --refresh
```

A copy continues where it stopped: each page of sent emails is saved with its offset in one transaction, so a crash resumes with the next page. A re-read adds nothing twice (the email id is the primary key), nothing is ever deleted from `smartlead_emails`, and a campaign whose emails read short of Smartlead's own total is recorded in `smartlead_progress.error` while the next campaign still runs. Three failed campaigns in a row stop the copy.

See what the local copy holds, counts only:

```
uv run python smartlead_tool.py report
```

The tables are `smartlead_campaigns`, `smartlead_categories`, `smartlead_leads`, `smartlead_emails` and `smartlead_progress`. The read-only `grafana_reader` role cannot read any of them.

## HubSpot experts (read only)

`hubspot_tool.py` copies HubSpot's expert contacts into the same PostgreSQL database. It only reads: the two requests are a `GET` of the contact property list and a `POST` search (HubSpot's search is a read). A redirect is refused, the service key travels only in the `Authorization` header, and the key is never printed.

A contact is an expert when any one of six signs is present: Contact Type is Expert (`attorney_type = corporate`), it has an expert bio, a CV, an hourly rate, a referral fee, or its "Active retainer" checkbox is ticked (`active_retainer`, stored as a true/false column). HubSpot allows at most five OR groups in one search, so the retainer mark is read by a second search, and a contact found by both is stored once. About a third of the experts have no Contact Type and are found by their bio alone, so every copied contact records which signs it has. Tax and private file fields (`w9`, `documents`) are never copied.

```
uv run python hubspot_tool.py copy
uv run python hubspot_tool.py report
```

`copy` reads every page of both searches before it writes anything (each search must return as many contacts as its own total), then saves the complete read in one transaction. Running it again updates every field and keeps `first_seen_at`. A contact that no longer matches is marked in `gone_at`, never deleted, and is cleared when it matches again. `report` prints counts only: experts, gone, each sign (the `retainer` sign is the active retainer count), Contact Type, lifecycle stage, and how many have an email, a bio or a CV.

Each prompt key is linked to its HubSpot contact by hand, once, in our own database. The expert must be a prompt key (`prompts/experts/<key>.txt`), and the contact must already be in the copy:

```
uv run python hubspot_tool.py link <expert> <contact id>
uv run python hubspot_tool.py unlink <expert>
uv run python hubspot_tool.py links
```

`link` replaces an earlier link for the same expert. `links` prints one line per prompt key: its contact and whether it is a retainer (`retainer yes` or `retainer no`), `contact gone` (the contact is no longer selected), `contact missing` (the link points at a contact the copy no longer holds), or `not linked`, then the counts. These commands never call HubSpot and never print a contact's name or email.

## Who may be emailed (the gatekeeper)

For one finished run, or a batch of them, `gate_tool.py check` writes one CSV line per attorney output with the first rule that decides whether that attorney may be emailed. A batch is checked as one list, so rule 7 picks one email per address and world over all of its runs. It only reads the database and its own prompts, it changes no row, and it never sends anything. A run cleared by retention cannot generate a new report.

```
uv run python gate_tool.py check --run 42
uv run python gate_tool.py check --runs 121-168
uv run python gate_tool.py check --runs 121,125,130-133 --at 2026-12-01T09:00:00Z
```

`--run N`, and `--runs` with a single id, write `output/gate_run_<run id>.csv`; `--runs` with more than one id writes `output/gate_runs_<first>-<last>.csv`, named by the lowest and highest run id. Its columns are the run id, row number, expert, retainer, email, case name, fit, confidence, world, reason, warm/cold/new, the date of the last email and notes. `retainer` is `yes`, `no` or `unknown` (the expert has no link, or no contact). `--at` is the check time; without it the database clock is used. Ineligible rows are kept in the report so a missing email or a non-fit can be explained there.

The reasons, in the order they are tested:

1. `no email` or `bad email`: the attorney row has no address, or one the address pattern rejects. Both stop the row before any history rule.
2. `no fit`: the case does not fit its expert, by the fit rules in `prompts/email_lookup_rules.json`.
3. `expert on hold`: the case fits, but its expert is in `HELD_EXPERTS` in `config.py` (experts the client holds back until they are confirmed). Such a case is never emailed and never takes the address from another expert's case. `HELD_EXPERT_NAMES` holds the same people under their HubSpot names.

   An expert without a prompt (named from HubSpot in a screened sheet's match run) has no verdict of their own: the match's fit and percentage are used, the notes say `no prompt, fit from the match`, and at the same fit an expert's own verdict wins the address.
4. `bounced`, `unsubscribed`, `blocked`, `do not contact`, `wrong person`, `pro se`, `not interested`: a block sign in the address's own world. The sub-account (`medilex_medical`) also honours main-account unsubscribes and `BLOCKED` leads, but not main-account bounces or categories. `not interested` is a sign only when `BLOCK_NOT_INTERESTED` is `True` in `config.py`; it is `False` (the client wants such lawyers emailed again about a new case).
5. `emailed N days ago`: we last emailed this address in the same world less than `MIN_DAYS_BETWEEN_EMAILS` (14) days before the check time. Exactly 14 days is allowed. An email that bounced on our own side never reached anyone and does not count.
6. `already emailed about this case`: a lead's custom fields, or an email's subject or body, holds the case's short name. Names shorter than 8 characters are not compared.
7. `older case`: the case was filed on or before our last email for the same expert. A missing or unreadable `Date Filed` is only a note. Which campaign belongs to which expert is `prompts/campaign_experts.json`; without an entry the note says `campaign unknown`.
8. `better case in this list`: one email per address and world per list. A case of a **retainer** expert wins over a case of a non-retainer expert, even when the non-retainer's fit is stronger. A retainer is an expert whose linked HubSpot contact has `active_retainer` ticked and is not gone; an expert with no link is `unknown` and counts as a non-retainer. Among cases in the same retainer group, strong fits come before possible ones, then the higher confidence score, the newer filing date, the lower run id and the lower row number. A case of an `all_named` expert counts here like any other, but it keeps its place after every judged fit.
9. Otherwise `may be emailed`.

`generic inbox` is a note, not a reason. The warm/cold/new column is `warm` when a lead or email of this address in the same world has a category in `WARM_CATEGORIES`, `cold` when an email reached it before, `new` otherwise.

The command refuses a run that is still running or stopped (`gate: run N is not finished`) and an empty mailing history (`gate: no mailing history copied`), and it warns when the copy is older than 24 hours. A batch refuses as a whole when one of its runs is not finished, was cleared or does not exist. The log holds counts only, never an address or a name, and ends with the retainer counts over the rows that may be emailed.

## Running

Open the input tab of the sheet in your browser, copy the address bar, and run:

```
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine
```

Keep the link in quotes, it contains `&` and `#`.

| Option | Default | Meaning |
|---|---|---|
| `--link` | required | Google Sheets link (or a bare sheet id). The tab open when the link was copied is the input tab. |
| `--expert` | required | Prompt file name in `prompts/experts/`, without `.txt`. |
| `--input-tab` | from the link | Input tab by name. Overrides the link. Without either, the first tab is used. |
| `--output-tab` | `Output run <run id>` | Tab to write this run's results to, in the same sheet. Created if missing. Must differ from the input tab. |
| `--start-row` | `2` | First sheet row to process. |
| `--limit` | all | Maximum number of rows to process. |
| `--skip-done-tab TAB` | | Leave out the complaints another tab of the same file already answered. May be given more than once. New expert runs only. See "Leaving out what is done". |
| `--claims-filter` | off | Use the sheet's `Claims` column to read only the complaints that can fit, and never pay OCR for the unlikely ones. New expert runs only. See "Reading only what can fit". |
| `--resume RUN_ID` | | Continue a stopped or crashed run with the settings stored on it. No sheet read. See "Continuing a stopped run". |
| `--export RUN_ID` | | Write the CSV and the tab of an earlier run again, then exit. No sheet read, no processing, no paid calls. |
| `--retry-failed RUN_ID` | | Retry only the failed rows of a finished run, then export again. See "Retrying the failed rows of a run". |
| `--no-email-lookup` | lookup on | Skip the paid Perplexity email lookup. |
| `--dry-run` | off | Show what the run would do and roughly what it costs, then stop. Nothing is paid for or written. |
| `--max-cost` | no cap | Stop once this many dollars are spent. Finished rows are saved; the log says which `--start-row` continues. |
| `--redo-changed` | | After a prompt change: extract the affected rows again (paid). See "Changing a prompt". |
| `--keep-old` | | After a prompt change: keep the old answers for the affected rows (free). |

Examples:

```
# Try the first 10 rows
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine --limit 10

# Continue from row 12 after that
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine --start-row 12

# Cheapest run: no email lookup
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine --no-email-lookup

# See what a run would cost before paying, then run it with a $5 ceiling
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine --dry-run
uv run python main.py --link "<sheet link>" --expert ariel_cohen_emergency_medicine --max-cost 5

# Write the CSV and the tab of run 12 again (no sheet read, no processing)
uv run python main.py --export 12
```

Every run writes its own tab, never into an earlier run's tab, and the table is written in one go, not appended row by row. Running the same input rows twice still costs twice, so use `--start-row` to continue a sheet.

To check a link without processing anything, use `--dry-run`. The log shows which sheet and tabs it resolved to, and the plan:

```
plan for prompt 9f3bd9581a55: 248 rows, 60 cached (free), 180 prompt changed, 8 new, 0 lookup owed, 0 no pdf. Estimated cost about $2.82
```

The estimate is rough: $0.015 per row that needs the LLM (`ESTIMATED_COST_PER_ROW` in `enrichment/config.py`, measured over a 258 row trial: $0.0085 per native PDF and $0.050 per scan). A link whose host is in `NON_PDF_HOSTS` (for example `formsite.com`) is counted as `no pdf`: it still runs and fails at `strip:` for free, so it costs nothing. Use `--max-cost` when it matters.

## Leaving out what is done

A big input file is often half done by an older system that stopped in the middle, or by an earlier run. `--skip-done-tab TAB` names the tab of the same file that holds those results, and every complaint it already answered is left out of the new run. The option may be given more than once, for several tabs.

A result row counts when its `complaint_cell_value` link is not blank, its `download_error` and `extract_error` are blank (a tab without those columns counts them as blank), and, when the tab has the expert's fit column, that value is not blank. One usable row is enough for the whole complaint, because the output has one row per attorney. Header names are read with or without a byte order mark and spaces around them, so a tab from an older system and one of our own output tabs both work.

The tabs are read once each, before a run is created. An unknown tab name, the input tab itself, the `--output-tab` of this run (it would be overwritten), or a tab with only a header stops the run before anything is paid for: it is most likely the wrong tab. Left out rows are counted before `--limit`, so `--limit 100` means 100 rows that will actually run.

```
uv run python main.py --link "<sheet link>" --expert sameer_somal_defamation_valuations \
    --skip-done-tab "Old results" --skip-done-tab "Output run 7" --dry-run
```

The log says `320 rows in the tab with a link` and `180 already done in Old results, Output run 7`. The dry run adds `already_done` to its summary, and the run stores the tab names in its settings, so `--resume` logs them again.

## Reading only what can fit

`--claims-filter` uses the sheet's own `Claims` column and `prompts/claims_filters.json` to read only the complaints that can fit, and to keep OCR away from the unlikely ones. The input tab must have a `Claims` column. The rule is per expert; the file holds the text columns to search, the words that mean the expert fits, the claims that are clearly worth reading, and the claims that cannot fit.

Each row with a link goes to one of three lanes:

- `read`: `Claims` is empty, or one of the read words appears in a text column (upper and lower case are the same), or one of its claims is a read claim. The row runs as usual.
- `native_only`: a claim the expert does not name and does not skip. The row still runs, but if the PDF is a scan whose text layer is not usable, it is never sent to OCR.
- `leave_out`: one of its claims is a skip claim. No job is made for it.

The log says `1300 to read, 400 native text only, 210 left out by claims`, and the dry run reports the same numbers as `to_read`, `native_only` and `left_out_by_claims`. The estimate prices a new `native_only` row at `ESTIMATED_LLM_COST_PER_ROW`, without the OCR a scan would cost; a `read` row keeps the flat `ESTIMATED_COST_PER_ROW`.

```
uv run python main.py --link "<sheet link>" --expert sameer_somal_defamation_valuations \
    --skip-done-tab "Old results" --claims-filter --dry-run
```

A `native_only` scan comes out as one row like any other text failure: `download_error` is `ocr: scan not read (--claims-filter)`, `pdf_downloaded` is `TRUE`, `ocr_used` is `FALSE`, and the case columns are blank. `--retry-failed` leaves such a row alone, because it would fail the same free way again; the retry dry run counts it on its own line. A `native_only` row that failed for any other reason is retried like every other row.

To read those scans later, run the same tab without `--claims-filter` and with every result tab as a done tab, so the complaints already answered are not paid for twice. That run also reads the rows the filter left out completely, scans included, so look at the dry run first:

```
uv run python main.py --link "<sheet link>" --expert sameer_somal_defamation_valuations \
    --skip-done-tab "Output run 12"
```

A run where nothing is left to do, because every row is done or left out by its claims, stops with `nothing left to do` and exit 0 before a run is created.

## Running a week from the job board

One command processes a whole week. The week tab has a header row `EXPERT | FILE | STATUS | Deadline` (more columns after `Deadline` are fine) and one row per expert file:

- `EXPERT` is the label in `prompts/expert_map.csv` (`board_label,prompt_key`), which says which prompt runs that file.
- `FILE` is the text `Open file`, hyperlinked to that expert's input sheet.
- `STATUS` is `NOT STARTED` for a row that is waiting. Rows with any other value are left alone.

Copy the link of the week tab and run:

```
uv run python main.py --board "<link to the week tab>"
```

| Option | Default | Meaning |
|---|---|---|
| `--board` | required | Link to the week tab. Processes every `NOT STARTED` row. |
| `--rows` | every waiting row | Only these week tab rows (the header is row 1), as numbers and ranges: `14`, `14,16,33`, `2-5, 9`. Every named row must be runnable, or nothing runs. |
| `--files` | `5` | Files processed at the same time. Each one gets its own Sheets service. |
| `--workers` | `10` | Row workers inside each file. |
| `--max-cost` | no cap | One total for the whole board. No new file starts and running files stop claiming rows once it is spent. |
| `--dry-run` | off | Show one plan line per waiting file and a total, then stop. Nothing is paid for or written. |
| `--no-email-lookup` | lookup on | Skip the paid Perplexity email lookup. |
| `--redo-changed` | | After a prompt change: extract the affected rows of every file again (paid). |
| `--keep-old` | | After a prompt change: use the cached answers from the older prompt (free). Without either flag, a file with such rows stays `NOT STARTED`. |

Rows that cannot run are logged once and skipped (`skip row 7: no prompt for '...'`): a status other than `NOT STARTED`, no spreadsheet link in `FILE`, or an `EXPERT` label with no prompt file.

To run only some rows of the week tab, name them with `--rows`. Row numbers are the sheet's own rows (the header is row 1), the same ones the log prints (`row 14: ...`):

```
uv run python main.py --board "<link to the week tab>" --rows 14,16,33
uv run python main.py --board "<link to the week tab>" --rows 2-5,9 --dry-run
```

Rows you did not name are not touched and are counted as `not chosen`, not as skipped. A named row that cannot run stops the whole command before anything is written or paid for, and the error names every such row with its reason (`row 11: no prompt for '...'`, `row 5: status is 'DONE'`, `row 99: not on the board`). This is deliberate: a request for rows should never leave one out silently.

If a file has rows scored with an older version of its prompt and neither `--redo-changed` nor `--keep-old` is given, the file is left `NOT STARTED` and `Progress` says how many rows are affected. Nothing is paid for or written to that file. Use `--dry-run` to see this before a real run.

For each waiting file the runner sets `STATUS` to `IN PROGRESS` and `Progress` to `starting`, then reads `Final` and runs it as a normal run. Progress becomes `run <id>: <done>/<rows>` and is written when the run starts and then at most once every 15 seconds per file, so a slow file still shows movement without one write per finished row. When the run ends it is exported to the sheet's `Output` tab (use `Output run <id>` when an earlier run already filled `Output`) and the CSV in `output/`. Then `STATUS` becomes `DONE`, `Progress` says `run <id>: <rows> rows, $<cost>`, and `Output` links to the written tab.

A file that cannot be opened, has no `Complaint Link` column, or fails in the database or the export gets `STATUS` `ERROR` and a `Progress` message with the step that failed. Its processed rows stay in the database, and the message says `--resume <id>` or `--export <id>`. The other files keep running. A file stopped by `--max-cost` stays `IN PROGRESS` with `Progress` `stopped at cost limit, run <id>: <done>/<rows>, resume with --resume <id>`.

Google Sheets allows about 60 reads and 60 writes a minute, so a call that Google refuses with a 429 waits 5, 10, 20 and 40 seconds and is tried again; a busy board does not mark a file `ERROR` just for asking too fast. When Google drops an idle connection instead (a `Broken pipe` after minutes of work), a read or a fixed range write is retried on a fresh connection after 1, 5 and 15 seconds, and when Google itself fails for a moment (500, 502, 503 or 504) the same calls are repeated after 5, 15, 30 and 60 seconds, while an append is never repeated, so a finished file still ends `DONE` and no row is written twice.

The dry run prints one line per waiting file:

```
row 12: Dr. Kathryn Maxwell -> katie_maxwell_family_medicine, 312 rows, 40 cached, 8 prompt changed, 264 new, about $4.08
board: 3 files, 412 rows, 90 cached, 302 new, 20 prompt changed, 0 no pdf, 0 rows not chosen, 0 files already hold results, about $4.83
```

With the default prompt mode, the dry run also warns which files a real run would leave `NOT STARTED`, for example `a real run would leave 1 files NOT STARTED (row 12); use --redo-changed (paid) or --keep-old (free)`.

The dry run also reads row 1 of every other tab of each file, to see whether the file already holds results from the older system (a header with both `pdf_url` and `expert_fit`, for example in `Sheet1`). It warns `row 14: already holds results in tab 'Sheet1'` and the total line counts those files in `with_results`, so nobody pays to extract a file that is already finished. A tab that cannot be read is only a warning and never fails the file. A real run does not make this check.

## Match runs

A match run is for a tab nobody has sorted by expert. It reads each complaint once with the neutral reader, asks Jev which experts fit, and then runs the full prompt of the best experts on the same complaint. It uses the same job queue, `--workers`, `--max-cost`, `--resume`, `--retry-failed`, `--export`, one tab at the end and the same Grafana screens as an expert run; only `runs.expert` says `match`.

```
# Free: the sheet is read, the plan is logged, nothing is paid or written
uv run python main.py --link "<sheet link>" --match --dry-run

# The real run. A paid match run needs --max-cost
uv run python main.py --link "<sheet link>" --match --max-cost 5 --workers 5
```

`--match` takes the whole tab: do not pass `--expert`, `--board`, `--resume`, `--retry-failed` or `--export` with it. A dry run builds no Mistral client, no OpenRouter client and no Jev session.

The plan says how much of the tab is already paid for:

```
match plan: 300 complaints, 0 no pdf, 2 repeats, 120 readings saved, 100 matches saved, 180 to read, 200 to match, 240 answers saved, 20 answers to buy, 3 lookups owed, 4 answers with an older prompt. Estimated cost about $5.10
```

A complaint is read once and matched once, and an expert's answer is never paid twice. A complaint that already has a reading only pays for the match; one that already has both only pays for the answers it still owes. The estimates are `ESTIMATED_COST_PER_MATCH_ROW` (a complaint nobody read yet: reading, match, the prompts, its share of OCR and lookups), `ESTIMATED_COST_PER_READING` and `ESTIMATED_LLM_COST_PER_ROW` in `enrichment/config.py`.

Two rows with the same `Complaint Link` would both be paid if they ran at the same moment, so only the first row of each link is queued. The others are named in one log line (at most 20 row numbers) and counted in the plan, the summary and `runs.settings->>'repeats'`. Links are compared with the spaces stripped, so ` https://... ` is the same link.

The saved answers of an expert follow the same rule as an expert run: if any were made with another version of that expert's prompt, the run stops with `prompt: up to N saved answers ...` until it is given `--redo-changed` (pay for them again) or `--keep-old` (use the old answers). The reader's version and Jev's version are stored on the run; if either changed since the run was made, `--resume` and `--retry-failed` say so once and continue, and the complaints they still have to do are read and matched again (paid), because a reading or match of another version is never used.

Three broad experts stand apart from the ranking, each with its own fit cut-off in `MATCH_APART` in `enrichment/config.py`: `medilex_medical` at 0.3, `raphael_sadiwa_life_care_planner` at 0.7 and `simon_dardashti_pain_management` at 0.9. An apart expert is predicted when its p1 + p2 reaches that cut-off, whatever `JEV_FIT_THRESHOLD` says; below it, it appears nowhere. It takes no place in the best five (`MATCH_FULL_PROMPTS`, 3 until 2026-12-01), and the experts that stand apart come after it, sorted by key. Its rows carry `match_rank` `apart`.

Who gets the full prompt: the first five ranked experts, then every later ranked expert whose `match_percent` is at least `MATCH_SURE_CONFIDENCE` (95, since 2026-12-02), then every apart expert. A later expert keeps its own rank in `match_rank` (6, 7 or 8).

`--screened <category>` is for a sheet that `screen_tool.py` has screened. Only the PRIORITY cases that one of our experts covers by job title are run (`--screened-decision REVIEW` runs the REVIEW cases instead), and they are matched with the HubSpot experts we may use instead of the experts with a prompt:

```
uv run python main.py --match --link "<sheet link>" --screened environmental_contamination --dry-run
```

An expert linked to a prompt (`hubspot_tool.py link`) still gets that prompt. Everybody else is matched by title and bio, and their rows come from the neutral reading: attorneys, firm, summary and claims, without a fit label or an outreach line. Because no prompt checks them, they are named only on a strong match, or on a possible match when the screening named them too. It cannot be combined with `--home-expert`, and `--resume` and `--retry-failed` keep it.

`--screened-cases uncovered` runs the cases none of our experts covers by job title (`all` runs both kinds, `covered` is the default). They are read and matched like the others, because the matchmaker may still find a strong match.

**When none of our experts suits a screened case**, its rows say which expert to look for, in three columns made for the sentences of a general campaign:

| Column | Example |
| --- | --- |
| `case_name_spec` | `Jane Roe v. Acme Tools` (the reader's short name, else the sheet's name shortened) |
| `expert_specialty_spec` | `a structural engineer`, `an environmental engineer` |
| `expert_specialty_spec_no_article` | `structural engineer` |

Nobody suits a case when every expert whose prompt was asked said no, and every expert known only by title has at most a possible match. A strong match, or a fit by an expert's own prompt, leaves the columns blank, except on a case no job title covers (`--screened-cases uncovered`): that one always has them, beside the match, because the expert matched is often from a neighbouring field. An expert whose answer failed leaves them blank until a retry. A case without any usable expert row gets one row per attorney from the neutral reading, with missing emails looked up. The specialty is the first expert the screening named, under its shared name in `specialty_groups.json`. Every new run of any kind has the three columns, right after the default ones; they stay blank outside screened sheets, because nothing there says which expert a case needs.

The tab of such a run shows only usable matches, possible ones included. Every expert whose own prompt said no, and every complaint that could not be read, goes to `Not a fit run <id>`: one row per case and expert, with the reason and who does fit the case.

`--home-expert <prompt key>` is for a tab that was searched for one expert, such as a file on the job board: that expert is asked on every complaint whose text could be read, even when the matchmaker did not choose it, so the run finds everything an expert run of that file would. It keeps its own rank when the matchmaker ranked it, otherwise its rows carry `match_rank` `home`. When nobody fits, its rows take the place of the reading's; when the reading or the match fails, its rows are written beside the error rows. It is stored on the run, so `--resume` and `--retry-failed` keep it. The tab and the CSV of such a run show only the home expert's fits, because the client reads a file searched for one expert as that expert's results: the home expert's rows that its email lookup rule calls a fit (`strong_fit` or `possible_fit`, the expert's own fit words such as `qualified`, or every row for an expert without a fit label), its failed rows, and the one error row of a scanned complaint that could not be read; never a not fit, another expert's row, or the match columns below. Everything left out stays in the database. A match run without `--home-expert` exports every expert with the match columns. No match run's tab shows a link whose PDF never came back (`download:` or `strip:` in `download_error`, the steps of `RETRY_NO_PDF_STEPS`): there is nothing to extract or enrich there.

The experts in `MATCH_LEFT_OUT` (in `enrichment/config.py`) have no place in the ranking: today `kenneth_solomon_slip_and_fall`, whose prompt is `anthony_andre_slip_and_fall`'s word for word. Their prompts still load, so one can be the home expert of its own file.

`medilex_medical` is also in `MATCH_FROM_READING`: its match-run rows are written from the neutral reading already paid for, and its prompt is not run. They carry the reading's attorneys (with phone and address filled as for any row), `plaintiff_firm`, `case_name_short`, `summary`, `claim_amount`, and `nature_of_suit` (the reading's claims joined with `; `). `expert_fit`, `confidence_score` and `outreach_one_liner` are blank on purpose: these rows get no outreach line, and that is not a warning. The step is recorded as `extract`, skipped, cost 0, `<expert>: written from the reading`. A saved answer of that expert is neither read nor written, and `--redo-changed` changes nothing for it. Its prompt still runs in an expert run or on the board.

Its attorneys without an email are looked up by its rule in `prompts/email_lookup_rules.json` like any expert. Because these rows write nothing to `extracts`, the answers are kept in the `reading_lookups` table, one per complaint and attorney, keyed by the first and last name. A lookup saved there, or in any expert's saved answer, is used across experts, runs and retries, so an attorney is paid for once per complaint; a failed lookup is tried again next time. An attorney whose last name is too short to be a name key is marked but never looked up for these rows.

`--resume` and `--retry-failed` see from the run that it is a match run and use its settings, so they need no extra option. A retry pays only for the expert that failed: the reading, the match and the other experts' answers are saved and reused. `--export` works the same as for any run.

A match run's table has six extra columns right after the default ones, in this order:

| Column | Meaning |
|---|---|
| `match_rank` | `1`, `2`, ... in rank order, `apart` for an expert outside the ranking, `home` for the home expert when the matchmaker did not rank it, `none` when nobody fits. |
| `match_fit` | `strong_fit` or `possible_fit`, on the rows of an expert that was asked. |
| `match_percent` | Jev's percentage for that expert, or the best percentage when nobody fits. |
| `matched_experts` | Every expert Jev predicted, with its percentage, in one cell. |
| `reader_summary` | The neutral reading's summary, the same for every row of the complaint. |
| `attorney_side` | `plaintiff`, `defendant`, `other` or `unknown` on the reading's attorney rows. |

When nobody fits, the reading's own attorney list is written as the rows, with `expert` empty and `match_rank` `none`. A failed text or reading is one error row; a failed expert leaves the other experts' rows in place. In Grafana, `One run` lists every expert of the run, `One complaint` lists the experts asked in rank order, and `Trends` draws the fit labels per expert from the same view (`v_job_experts`).

## Continuing a stopped run

A run that stops at `--max-cost`, or whose process dies, keeps every finished row in the database. Continue it with:

```
uv run python main.py --resume 12
```

Only one process works on a run at a time: a second `--resume` of the same run is refused. A job that was in progress when the process died goes back in the queue right away, so `--resume` directly after a crash picks it up without waiting. Progress counts every job of the run, not only the jobs this resume did.

The run is exported when it has no jobs left. While jobs remain, the log says `run N: M jobs left, not exported yet, continue with --resume N`, so a half-finished `Output` tab is never published. A run stopped on purpose at the cost limit can be exported as it is with `--export 12`; rows that were never started are left out.

For a file started from the job board, `--resume` also updates the week tab. It finds the row by `EXPERT` and `FILE` link, sets `STATUS` `IN PROGRESS`, keeps `Progress` live, and ends with `DONE`, the final `Progress` and the `Output` link, or `ERROR` with a hint; a file that ends in `ERROR` makes the command exit 1. When the row moved, the one matching row is used; when no row or several rows match, the run still finishes and only the board is left alone.

A board file whose rows all finished but whose export failed, or whose process died during the export, is resumed the same way: no worker runs, no paid call is made, the export is tried again and the row becomes `DONE`.

## Retrying the failed rows of a run

A finished run can still contain rows that failed for a passing reason: a link that never held a PDF, a scan Mistral refused because it was overloaded, or an AI reply without an `attorneys` list. `--retry-failed` tries only those rows again and leaves every good row alone, without a paid call or a new `finished_at`:

```
uv run python main.py --retry-failed 12 --dry-run
uv run python main.py --retry-failed 12
```

It works only on a finished run; an unfinished one is continued with `--resume`. The expert, email lookup and prompt settings come from the run, like `--resume`. A dry run lists how many rows would be retried per kind of error (`download: 404 Client Error`, `ocr: 503 ...`) and the rough estimate, and changes nothing. The estimate is per row now: a scan is priced by the page count recorded when it was read (`$0.002` a page plus the extraction), a native row that failed in the AI by the extraction alone, and anything else by the flat `ESTIMATED_COST_PER_ROW`. The dry run also names the biggest single row (`largest: row 20, about $0.18 (84 page scan)`). With no failed rows it says so and exits 0. Links on `NON_PDF_HOSTS` are never retried, and a row that only carries a warning is not a failure.

A row is not retried for ever: one that already failed `RETRY_MAX_ATTEMPTS` times (3, counting the first try and every retry) is left out, and the log says how many rows were left out for that reason. Jobs from before attempts were counted have 0 and stay retryable.

Without `--dry-run` the failed jobs go back in the queue with their old output, error and cost, the run is set to `running`, and the command continues through the same path as `--resume`: workers, `--max-cost`, then the export, and the board row's `STATUS`, `Progress` and `Output` when the run has one. A row that fails again stays failed; nothing is tried twice in one command. The old and new cost of a retried job are added, so the run's cost still equals the sum of its recorded steps.

The retry is exported to the run's old tab only when that tab still holds exactly the table the run exported. If the tab was edited, sorted or deleted by hand, it is left alone and the retry goes to the next free `Output run <id> retry <n>` tab; the log says why and a board row's `Output` link follows the new tab. When the old tab is the run's own and the new table is shorter or narrower, the new table is written over it and the old rows below and columns to the right are cleared, so nothing of the earlier table is left; that is checked again right before the write. An edited tab is never cleared, and no tab is ever deleted.

## Running on a server

The VPS runs everything in Docker: PostgreSQL in the `db` service, the pipeline in the `app` image built from this repo. The database data lives in the `pgdata` Docker volume, so it survives restarts and image rebuilds. Secrets stay outside the image and are mounted at run time.

```
git clone <repo> && cd enrichment_automation_using_llm
cp .env.example .env                     # fill in the keys, as in Setup
# copy service_account.json into the repo folder
docker compose up -d db
docker compose build app
```

Create the tables once (safe to run again):

```
docker compose run --rm --entrypoint uv app run --no-sync python db_tool.py init
```

`docker compose run --rm app <args>` runs the pipeline with the same options as `main.py`:

```
# Free plan of the first rows
docker compose run --rm app --link "<sheet link>" --expert ariel_cohen_emergency_medicine --dry-run

# Then a small paid run
docker compose run --rm app --link "<sheet link>" --expert ariel_cohen_emergency_medicine --limit 10
```

Inside the compose network `DATABASE_URL` is `db:5432`, whatever `.env` says: the host port `5433` stays for running the code on the machine itself. The database password goes into that connection string, so keep it URL-safe (letters and digits, or percent-encode it). `./service_account.json` is mounted read-only and `./output` is mounted for exports, so both work from outside the container.

`backup.sh` dumps the database to `backups/enrichment_<date>.sql.gz` and keeps the newest 14 (`BACKUP_KEEP`). With a label (`./backup.sh before-update`) it writes `backups/manual_<date>_<label>.sql.gz` and keeps the newest 5 of those (`BACKUP_KEEP_MANUAL`); the two kinds are counted apart. An empty dump is refused. Add it to cron for a nightly dump at 03:15:

```
15 3 * * * cd /srv/enrichment_automation_using_llm && ./backup.sh >> backups/backup.log 2>&1
```

The dumps hold client case data; `backups/` is git-ignored. Copying them somewhere off the server is a separate step.

## Our own OCR server

Scans are read by Mistral by default and nothing changes. A GPU server can read them with our own PaddleOCR-VL service instead: start `ocr_service/` on that host and put `OCR_BACKEND=local` in that server's `.env` (blank or missing means `mistral`; any other value stops the app at startup) (and `LOCAL_OCR_URL` when the service is not on `host.docker.internal:8200`). The service is free per page, so a local scan records cost `0.0` and makes no spending reservation; a scan the service cannot read fails at `ocr:` like any other row and is retried with `--retry-failed`. The app container reaches the host through the `host.docker.internal:host-gateway` entry in `docker-compose.yml`. The service returns page text with image and div tags removed and HTML tables flattened to plain lines whose cells are joined by ` | `; the client decodes HTML entities (`&amp;` and the like) the same way the Mistral path does.

The service needs its own Python 3.10 environment with Paddle; it is not part of the app image. Start it on the GPU host:

```bash
cd /opt/ocr && source paddle/bin/activate
python -m ocr_service.server --host 172.17.0.1 --port 8200 --workers 3
```

Use the host's Docker bridge address (normally `172.17.0.1`), not `127.0.0.1`: the app container cannot reach a service bound to loopback. See `ocr_service/README.md` for the options, the health check and the systemd unit.

## Retention

Complaint texts and the answers made from them are kept for 90 days after they were made (`RETENTION_DAYS` in `enrichment/config.py`), then deleted. The date is `created_at`, not the last time a row was used, and the database's clock decides. There is no option for a shorter time.

Deleted after 90 days: the rows of `extracts`, `ocr_texts`, `readings`, `reading_lookups`, `matches` and `match_checks`, the saved content of every job of an old run (`output_rows` becomes NULL, `input_row` keeps only `row_index` and `Complaint Link`, and `error` keeps only a safe step label such as `extract` or `download`), and the `output/run_<id>.csv` files whose run is that old. A CSV without a run row in the table goes by its own file time. Each old run row stays and gets `cleared_at`; every other file in `output/` is left alone. A run that a resume still holds is cleared, and its file deleted, by a later purge, never in the middle of the run.

Kept for ever: the run and job rows (so the screens still count rows, failures and money), `job_steps`, `tool_costs`, the `smartlead_*` tables and the spending views, and the backups. The screens keep working for a cleared run; only columns that need the deleted text become empty. A cleared run's `--export`, `--resume` and `--retry-failed` stop before writing anything, so a tab is never overwritten with an empty table. A resume holds the run lock before it reads `cleared_at`, so a purge and a resume cannot overlap.

`db_tool.py purge` only prints the counts and changes nothing. `db_tool.py purge --yes` deletes them and prints the same counts. Rows are handled in transactions of at most 1,000, so a stopped purge can be started again, and two purges at once do not fight: the second says another purge is running and exits 0. A database error in one part is reported and the other parts still run, then the command exits 1. No text of a row is ever printed.

```
uv run python db_tool.py purge          # dry run: counts only
uv run python db_tool.py purge --yes    # delete
```

Run it every night after the backup, from the server:

```
30 3 * * * cd /srv/enrichment_automation_using_llm && docker compose run --rm --entrypoint uv app run --no-sync python db_tool.py purge --yes >> backups/purge.log 2>&1
```

After updating the code, run `db_tool.py init` once to add `runs.cleared_at` and `jobs.cleared`.

## Grafana screens

Grafana shows what is running, how far it is, what it cost, what failed, and the steps of one complaint. It only reads: nothing on the screens starts, stops or changes a run. It listens on `127.0.0.1:3000` only and is reached through an SSH tunnel, and it logs in to PostgreSQL with its own role, `grafana_reader`, which may select the three `v_` views and cannot read a table. Attorney names, emails, phones and addresses are not in the views at all.

Add the two Grafana passwords to `.env` (letters and digits are safest):

```
GRAFANA_DB_PASSWORD=...
GRAFANA_ADMIN_PASSWORD=...
```

Create or update the read-only role after the tables exist. The command fails loudly when `GRAFANA_DB_PASSWORD` is empty, and it is safe to run again:

```
docker compose run --rm --entrypoint uv app run --no-sync python db_tool.py grafana-reader
```

After running `db_tool.py init` again for a schema change, run this command again too: a view that had to be recreated loses its grants.

Start Grafana alone (a plain `docker compose up` does not start it, because it is behind the `grafana` profile):

```
docker compose --profile grafana up -d grafana
```

Grafana refuses to start while either password is empty, so it can never come up with the default `admin` / `admin` login or an empty database password.

Open a tunnel from your machine, then open `http://127.0.0.1:3000` and log in as `admin`:

```
ssh -L 3000:127.0.0.1:3000 <user>@<your-server>
```

The four screens are `Runs now` (live runs with progress bars, money spent today and in the last hour, failures in the last hour, rows in progress and how long they have been at it, and interrupted runs with the `--resume` hint), `One run` (pick a run, filter by status and fit, click a row number to open its steps), `One complaint` (pick a run and row: every step in order, duration, cost, status, provider, tokens, detail and attempt), and `Trends` (cost per day and expert, average cost per complaint, scans against native text, failures by step, fit labels per expert, and an `AI providers` table with calls, failures, cost, average cost, average seconds and tokens out per provider and step). Times follow the browser's time zone and money is in US dollars. Runs made before task 017 have no steps; the screens show `no steps recorded` for them, and steps made before task 023 show `not recorded` in the provider table.

To change the database password, edit `GRAFANA_DB_PASSWORD` in `.env`, run `db_tool.py grafana-reader` again, then recreate Grafana so it reads the new value: `docker compose --profile grafana up -d --force-recreate grafana`. To change the Grafana admin password, the env value only sets it on the first start, so reset it in the running container instead, then update `.env` to match:

```
docker compose --profile grafana exec grafana grafana cli admin reset-admin-password <new-password>
```

The dashboards and the data source are provisioned from `grafana/`, so a new container loses nothing. Grafana's own users and settings live in the `grafana_data` volume.

## The input sheet

The input tab needs a header row with a `Complaint Link` column. Every other column is ignored. Rows whose link is empty or not a URL are skipped. With `--claims-filter` it also needs a `Claims` column, and the columns named in `prompts/claims_filters.json` are read for the words.

## The output

Each run is exported when its workers finish: a CSV at `output/run_<run_id>.csv` and a tab in the input sheet named `Output run <run_id>` (unless `--output-tab` gave it another name). The tab is created if missing. The CSV is written before the sheet, so a failed sheet write still leaves the CSV on disk.

The rows stay in the database, so nothing is lost if the export fails. The log says how to retry it:

```
uv run python main.py --export 12
```

`--export` reads only the database and that one sheet. It does not read the input tab and makes no paid calls. A run that `--max-cost` stopped early is exported only on purpose, with `--export N` or after `--resume N` finishes it; rows that were never started are left out.

One row per attorney. A case with no attorneys, or a row that failed, still gets exactly one row, so every input row is accounted for.

| Column | Meaning |
|---|---|
| `row_index` | Row number in the input tab. |
| `expert` | Which expert prompt scored the row. |
| `complaint_cell_value`, `pdf_url` | The input link. |
| `pdf_downloaded` | `FALSE` when the link gave no PDF (for example formsite links). |
| `download_error` | Why getting the PDF text failed (`download:`, `strip:`, `native:`, `ocr:`). A scan whose text layer is unusable and that `--claims-filter` did not let pay for OCR says `ocr: scan not read (--claims-filter)`. |
| `extract_error` | Why the LLM step failed. |
| `extract_warning` | The data was kept but something is off, such as a blank one-liner that was replaced by the fallback. |
| `ocr_used` | `TRUE` when the PDF was a scan. |
| `attorney_first_name` ... `attorney_address` | One attorney. |
| `plaintiff_firm` ... `outreach_one_liner` | Case fields from the expert prompt. Any new field a prompt adds becomes a new column. |
| `needs_email_search` | `TRUE` when the complaint had no email for this attorney. |
| `search_query` | The question sent to Perplexity, empty if no lookup ran. |
| `email_source` | `document` (from the complaint) or `lookup` (found by Perplexity). |
| `email_check` | For looked up emails only: `domain matches firm`, `domain does not match firm`, `generic inbox` or `no firm to compare`. A flag for review; nothing is rejected. |

New columns are added at the end of the header automatically. Existing columns never move.

The one-liner is never blank: when the model returns nothing usable (blank, a leftover placeholder such as `[CASE_NAME]`, a drafting note, or a line too short to use), the pipeline writes one from `prompts/oneliner_fallbacks.json`, which holds the openers, tail and generic wording per expert, picks the opener by row so a rerun gives the same sentence, and marks the row with a warning. Phone and address are also filled across the complaint before the result is cached: attorneys at the same address share them, and any gap left after that is filled from the first phone or address in the complaint. `prompts/email_lookup_rules.json` sets who gets an email lookup, per expert: a field and the values that want a lookup (`expert_fit` with `strong_fit` and `possible_fit` by default, `high` and `medium` for Sedlik, `morhaim_status` for Morhaim), or `all_named` for every named attorney without an email whatever the fit. An attorney that was already asked keeps its `search_query` and is never asked again.

## Cost

Every row logs its cost (`row 12: cost $0.0081`) and the run ends with a summary that includes `cost_usd`. Cost is never written to the sheet.

Measured on real runs: about $0.0085 per native PDF and $0.050 per scan, $0.015 per paid row over all of them (258 rows). Long complaints cost more in the LLM step.

Paid calls are never retried, so a failure is not billed twice. The one exception is an OCR call that Mistral refuses with HTTP 503 because it is overloaded: the scan reader waits 15 and then 45 seconds and asks once more with the same document (a refused call was not billed). No other OCR error, LLM call or email lookup is ever repeated.

The expert call has an output limit of 40,000 tokens (`EXTRACT_MAX_TOKENS` in `enrichment/config.py`), and reasoning tokens count toward it. A reply that stops at the limit is a failed row, never a half cut JSON, and its cost is kept. The limit comes from 204 real answers: the highest was about 29,000 output tokens ($0.048 at $1.20 per million), while one runaway reply spent about 72,000 reasoning tokens twice and answered nothing.

## Monthly spending stop

There are two amounts for a month: an **alert** amount and a **stop** amount. Their defaults are in `enrichment/config.py` (`MONTHLY_ALERT_USD = 1600.0`, `MONTHLY_STOP_USD = 2000.0`). `db_tool.py init` stores them in the one row of `spending_limits` when that table is empty; a stored row always wins, so applying the schema again never changes what you set.

```
uv run python db_tool.py limits                                  # this month's spending, both amounts
uv run python db_tool.py limits --alert 1800 --stop 2200         # set both, no new deploy
```

The amount spent is every paid call whose time is in this month, 00:00 UTC to now: the steps of runs and the tools' own calls, from `v_spend`. The database's clock decides the month, not the machine that runs the command.

Every paid call takes a reservation in `spending_reservations` before it starts. The reservation is written in one transaction that locks the one `spending_limits` row, so two commands cannot both take the last affordable dollars. Spending and holds are read in one statement, so an admission never counts an old amount beside a hold that was settled in between. The reservation is settled in the same transaction as the durable cost (the `job_steps` or `tool_costs` row), so a dollar is counted once: either both the cost and the settle commit, or neither does. A call that costs more than its estimate still records its real bill and blocks the next admission.

At the alert amount a command writes one warning with both numbers and keeps going. At the stop amount no new paid work starts in any command:

- A new expert run, match run, board run, resume or retry with paid work stops before it creates a run, puts a job back in the queue or writes a board row. The command fails with `budget: this month's stop amount of $S is reached ($M spent or held), nothing was started`.
- A run already in progress claims no more jobs after a paid call was refused. A job with a refused paid call goes back to `queued`, and the work already paid for is kept (OCR text, extract, reading or match), so `--resume` after the limit is raised continues it without paying for that work again. The run ends `stopped`, its summary has `stopped_by: "month"`, and the log says `run N: monthly stop amount of $S reached, continue with --resume N after the limit is raised or in a new month`.
- On a board, later files stay `NOT STARTED` and the file that stopped keeps `IN PROGRESS` with `Progress` `stopped at monthly limit, run <id>: <done>/<rows>, resume with --resume <id>`.

A run whose rows are already cached makes no paid call, so it still runs at the stop amount and writes its answers. Dry runs, `--export` and the free commands are never refused; a dry run at the stop amount still prints the plan and logs this month's spending. A dry run only reads the budget: it warns about an expired hold and still shows the plan, while a real run marks the hold unresolved and blocks new paid work. A resume or retry with nothing paid left (a finished board run that only redoes its export) is not refused either.

If a cost could not be written to the database, its reservation stays unresolved and no new paid work starts until it is reconciled. `db_tool.py limits` shows such a reservation; `db_tool.py limits --clear-unresolved` counts the reserved amount as spent and releases it, and two operators running it at once count each hold only once. A reservation left by a process that died expires after 15 minutes (`BUDGET_RESERVATION_SECONDS`) and is kept as unresolved, because its call may have been billed. Confirmed zero-cost work releases its hold at once.

The `Runs now` screen in Grafana has one panel, `This month vs stop`, with this month's spending beside the stop amount, from the `v_month` view.

## Cache

Finished rows are cached in `.cache/`, keyed by expert and PDF link, so no document is paid for twice. Rerunning a cached row costs nothing. Rows that failed are not cached and are retried on the next run.

A row cached during an earlier run is still owed a lookup when lookup is on and an attorney under today's rule has never been tried (blank `search_query`); the next run pays only for that lookup. An attorney that was already tried is never asked again, even when nothing was found.

An answer without the fit label its prompt asks for is a failed row, not a saved one. The label is `expert_fit` when the prompt's JSON structure asks for it, otherwise the field named by the expert's lookup rule (`morhaim_status` for Morhaim); a prompt that asks for no fit label is unchanged. A fresh reply without it fails with `validate: expert_fit is missing` (the real field name), is not cached, and pays for no email lookup. An old saved answer without it counts as new, so the row is extracted again and the old entry is replaced, and `--retry-failed` treats a finished row without it as a failed row.

Text from scanned (OCR) documents is kept too, in `.cache/ocr/`, keyed by PDF link only. Any expert and any prompt version reuses it, so a document is never OCR'd twice. Text-layer documents are simply downloaded again, which is free.

To force a row to be processed again, delete its file from `.cache/`. The cache holds client case data and is not committed.

Check and clean the cache with `cache_tool.py`. It needs no sheet link and makes no paid calls:

```
uv run python cache_tool.py stats                          entries, OCR texts, size, experts, fits, prompt versions, cost stored, what a prune would remove
uv run python cache_tool.py prune                          dry run: shows what would be deleted, deletes nothing
uv run python cache_tool.py prune --yes                    delete entries not written or used for 90 days
uv run python cache_tool.py prune --older-than-days 30 --yes
```

Age counts from when an entry was last written or used by a run, so a complaint that keeps coming up is never pruned. The default of 90 days is `CACHE_MAX_AGE_DAYS` in `enrichment/config.py`. A pruned document is simply paid for again if it shows up later. Unreadable entries, leftover `.tmp` files and kept OCR texts are pruned by the same age rule. Copying `.cache/` without keeping file times (plain `cp` instead of `cp -p`) resets every entry's age.

## Matchmaker tools

`match_tool.py` starts with the free groundwork for choosing an expert for a complaint: `prompts/expert_profiles.json` holds a draft specialty, group, accepts and rejects for every prompt, `enrichment/answer_key.py` reads the judged fits already in `extracts`, and `enrichment/match_baseline.py` scores a case by word overlap as the floor an AI matchmaker has to beat. Run `uv run python match_tool.py profiles` to validate the profile file, and `uv run python match_tool.py eval` to print counts and rates overall and per expert; a rate with an empty sample is shown as `no rate`, never as a pass or fail.

`uv run python match_tool.py ai-eval --engine deepseek --per-expert 10 --seed 1 --max-cost 1.00 --workers 5` asks one matchmaker on a sample of the saved answers, stores every paid answer so a stopped run continues for free, and prints its report and the free baseline report on the same cases, with cost, time, failures and dropped counts. `--engine jev` runs the Jev decision model on the same sample; it stores every level probability, so a threshold can be chosen later without paying again. Add `--dry-run` to see how many cases, how many are already stored, the estimate and the experts short of cases, without calling anything. `output/match_misses_<engine>.csv` lists the judged pairs that went wrong, with the engine's reason (empty for Jev) and the summary.

`uv run python match_tool.py compare --per-expert 10 --seed 1` is free. It scores both engines and the baseline on the cases both engines have already answered, one report under the other. `uv run python match_tool.py thresholds --per-expert 10 --seed 1` is free too: it splits the answered cases into two halves by the last hex digit of the url's sha256 and prints the numbers for every fit and strong threshold side by side. Neither command calls an API or chooses a threshold for you.

`uv run python match_tool.py check-unjudged --per-expert 10 --seed 1 --check-seed 1 --strong 60 --possible 30 --below 20 --per-expert-pairs 4 --max-cost 1.00 --workers 5` asks the full expert prompt for a sample of the pairs Jev predicted but nobody judged. The chosen pairs are stored in `match_checks` before the first paid call, so a stopped check continues with the same pairs even when the answer key grows; a pair that already has a saved answer costs nothing. The report counts strong, possible, not fit and failed per band and per expert, and `output/match_check_wrong.csv` lists the wrong pairs with the expert's reason and the summary. Add `--dry-run` to see the pairs per band and expert, how many are already answered, how many cannot be checked, how many urls are not usable, and the estimate, without calling or storing anything. `uv run python match_tool.py check-report --seed 1 --check-seed 1` prints the same report again for free.

`uv run python match_tool.py read --per-expert 10 --seed 1 --limit 150 --max-cost 1.00 --workers 5` reads a sample of complaints with the neutral reader in `prompts/reader.txt`: one call per complaint, with no expert and no opinion about fit, which writes a summary, the attorneys and the case data. Only cases Jev has answered and whose text is free are read, in an order given by `sha256(seed + url)`, so a smaller `--limit` is always the first part of a larger one. The reading is stored in `readings` before the next case starts, so a stopped read continues for free and a case is never read twice; a failed call is not stored. Add `--dry-run` to see how many cases there are, how many are already read and the estimate, without calling or storing anything. The log holds counts and failures by kind, never a url or a summary.

`uv run python match_tool.py ai-eval --engine jev --summary reader --per-expert 10 --seed 1 --max-cost 1.00 --workers 5` sends Jev the neutral reading's summary instead of the summary an expert prompt wrote. Only cases with a stored reading are asked, nothing else of the reading is sent, and Jev's version holds the reader's version, so both answers of one case are kept apart. `--summary expert` is the default and works exactly as before.

`uv run python match_tool.py compare-summaries --per-expert 10 --seed 1` is free. It takes the cases Jev answered on both summaries, prints the two reports under each other at the same thresholds, how often the two put a judged pair in the same band, and how the reading's attorney list compares with the saved answer's: the same set of emails, the reading has fewer or more, one side has none, and the same for the number of attorneys. Nothing is called and no email, name or firm is printed.

## Finding out which experts to look for

`screen_tool.py` screens a category sheet before any expert is chosen: which kinds of experts are worth looking for, what they would be asked, and which cases support that. It reads the sheet's own columns only. No PDF is opened, nothing is looked up or sent.

```
uv run python screen_tool.py run --link "<sheet link>" --category employment_wages --dry-run
uv run python screen_tool.py run --link "<sheet link>" --category employment_wages --max-cost 1.00 --workers 5
uv run python screen_tool.py run --link "<sheet link>" --category consumer_claims --all --max-cost 5.00 --workers 30
uv run python screen_tool.py export --link "<sheet link>" --category employment_wages
uv run python screen_tool.py export --link "<sheet link>" --category environmental_contamination --experts --replace
```

- **Prompts:** `prompts/screening/system.txt` is shared by every category, and `prompts/screening/<category>.txt` is added after it. A new category is a new file. `SCREENING_CATEGORIES` in `config.py` maps the category in a sheet's name (such as "Consumer Claims") to its file.
- **Every row:** `--all` screens each row with a Radar Link once, in sheet order. It takes no `--per-kind` or `--kinds`. The log shows progress every 500 rows. The dry run prices a row without a summary lower, because it is judged on its labels alone.
- **The pilot:** `--per-kind` rows (default 16) of each of six kinds: no summary, group-wide, complex compensation, one person's wage claim, termination, other. `--kinds termination,other` picks only the kinds you name. The choice comes from `--seed` and the Radar Link, so the same command picks the same rows, and a larger `--per-kind` keeps the rows already screened.
- **Results** are stored in `screenings`, one per category and Radar Link. A row that this prompt already answered costs nothing; after a prompt change the same result is updated. An answer that is malformed is stored as held, with its raw text, and is not paid for again. `--retry-held` asks those rows again on purpose, and a new answer replaces the held one. A call that failed is not stored, so the next run asks it again.
- **Checks:** the case name and link always come from the sheet. A PRIORITY without an expert, a disputed question, a supporting fact, a record or any stakes is held. `flags` marks what a person should look at, such as an amount that is not in the summary.
- **Export** writes `Screening results` (every case, PRIORITY first) and `Specialty shortlist` (PRIORITY cases only, each counted once per specialty) to the same sheet, and both as CSV files in `output/`. The input tab is never written. A tab that already holds data is refused unless `--replace` is given.
- **`export`** writes only the results of the rows in the linked tab, with that tab's row numbers, because one category can be screened from several sheets.
- **`export --experts`** (free, no AI call) names our own experts: each PRIORITY case gets `expert` and `second_expert`, up to three names from the HubSpot copy with active retainers first, or `RECRUIT: <SPECIALTY>` when nobody fits. The shortlist gets `expert` and `cases_to_recruit_for`. An expert may be named with a referral fee above 0 or as an active retainer. `prompts/screening/expert_titles.json` says which words in a job title cover which words in a specialty; a specialty with no rule there always says RECRUIT, so add rules before using it on a new category. The names are suggestions: a title shows the field, not whether the expert would take the case. A third tab, `No Experts Found` (`--missing-tab`), lists the PRIORITY cases nobody covers and who to recruit, with the same three columns. It has no contacts: `main.py --match --screened <category> --screened-cases uncovered` reads the complaints and finds them.
- `prompts/screening/specialty_groups.json` lists, per category, the names that mean one specialty, because one word can mean different specialties in two categories. Every category has a list; a category without one would keep the names the model used. The first group with a matching word wins, and a name no group knows stays as it is.

The monthly spending stop applies. `--max-cost` counts the calls in flight too.

## Changing a prompt

Every cached answer remembers which version of the prompt wrote it (a short fingerprint like `9f3bd9581a55`, shown in the log and in `cache_tool.py stats`). Changing any word of the prompt gives a new fingerprint. Spacing and line breaks do not count.

After a prompt change, a run refuses to start if any of its rows were answered by the old version, and says how many:

```
prompt: 180 rows were made with a different version of the prompt. Rerun with --redo-changed to pay for them again, or --keep-old to use the old answers
```

So an edit, accidental or not, never costs money until someone chooses `--redo-changed`. A redo pays for the LLM step only (about $0.005 to $0.01 per complaint); OCR text is reused.

A client asking for a new column is a prompt change too: add the field to the JSON in the prompt, and the output gets a new column for it automatically. A good routine:

```
# 1. edit prompts/experts/<expert>.txt
# 2. see what it will cost
uv run python main.py --link "<sheet link>" --expert <expert> --dry-run
# 3. try it on 20 rows, in a new tab so old and new answers do not mix
uv run python main.py --link "<sheet link>" --expert <expert> --redo-changed --limit 20 --output-tab "Output v2"
# 4. check the new column in the sheet, then do the rest
uv run python main.py --link "<sheet link>" --expert <expert> --redo-changed --start-row <next row> --output-tab "Output v2"
```

Prompts are committed to git, so `git log -p prompts/` shows what changed and when.

## Prompts

- `prompts/experts/<expert>.txt`: one prompt per expert. The file name is the `--expert` value. It must contain `{{pdf_text}}` and `{{opener_number}}`, and keep the line `Return EXACTLY this JSON structure:` followed by the JSON shape (a test checks that every field in it reaches an output column). The JSON shape must have an `attorneys` list (`first_name`, `last_name`, `email`, `phone`, `address`), `case_name_short` and `outreach_one_liner`. Columns shared by all experts keep one name and one scale: `case_name_short` (format "Party A v Party B"), `expert_fit` (`strong_fit`, `possible_fit`, `not_fit`), `fit_reason`, `confidence_score` (0 to 100), and a one-liner on every row. Templates start with `[OPENER]`, not a hard-coded "I came across". Tests check all of this, and also that no prompt is a copy of another or contains leftover drafting text.
- Email lookup follows `prompts/email_lookup_rules.json`, one rule per expert: a field and the values that want a lookup (`expert_fit` with `strong_fit` and `possible_fit` by default), or `all_named` for every named attorney without an email whatever the fit. A prompt may keep its own scale in another field (for example `fit_level`), and the rule can name that field. An expert without an entry uses `default`; if its prompt has no `strong_fit` and no rule, the run logs a warning that no lookups will run.
- `prompts/experts/` holds 31 expert prompts. 28 were converted from the n8n workflows on 2026-10-11 and have not been run yet; do a `--dry-run` and a small `--limit` run before a full sheet.
- `prompts/email_lookup_system.txt`, `prompts/email_lookup_user.txt`: the Perplexity lookup. Placeholders: `{{first_name}}`, `{{last_name}}`, `{{firm}}`, `{{address}}`, `{{phone}}`.

A missing or extra placeholder stops the row with a `prompt:` error instead of sending a broken prompt.

## Models

Set in `enrichment/config.py`:

- Extraction: `deepseek/deepseek-v4.1-flash` via OpenRouter.
- Email lookup: `perplexity/sonar` via OpenRouter.
- OCR: `mistral-ocr-2512`, pinned on purpose (the `latest` alias moved to a version at double the price).

## AI providers

OpenRouter can route a request to any of dozens of endpoints, in different countries, with different data policies, precisions and prices. The pipeline does not let it choose. Every request carries the provider rule from `enrichment/config.py`, and only an endpoint that matches all of it may answer:

- `EXTRACT_PROVIDER` for the extraction model: `coreweave/fp8`, then `inference-net/us`, then `open-inference/fp4` (lower precision, only when the other two cannot answer), nobody else; `zdr: true` (the provider keeps nothing), `data_collection: "deny"`, and `require_parameters: true` (the endpoint must honour JSON mode).
- `LOOKUP_PROVIDER` for the Perplexity email lookup: `perplexity` only, `zdr: true`, `data_collection: "deny"`.

`EXTRACT_PROVIDER_NAMES` and `LOOKUP_PROVIDER_NAMES` hold the display names those endpoints answer with. A reply from any other name, or with no name, fails the row with `llm: answered by <name>, which is not allowed` and its cost is kept. When no allowed endpoint can take the request, OpenRouter returns an error and the row fails like any other LLM error. Nothing is sent anywhere else and nothing is retried.

The user chooses these providers. Changing a slug, adding one, or loosening `zdr` or `data_collection` needs a look at that provider's location and data policy first. Keep the slug and the display name in step: a name that does not match is treated as an unallowed provider.

Who answered, and how many tokens it took, is stored on the `extract` and `email_lookup` steps in `job_steps` (`provider`, `tokens_in`, `tokens_out`, `tokens_reasoning`). The `One complaint` screen shows the first three columns of a step, and the `Trends` screen has an `AI providers` table with calls, failures, cost, average cost, average seconds and tokens out per provider and step. Steps with no AI call show as `not recorded`.

After updating the code, run `db_tool.py init` once to add the columns and the view, then `db_tool.py grafana-reader` again, because the recreated view loses its grants:

```
uv run python db_tool.py init
uv run python db_tool.py grafana-reader
```

## Reading PDF text

The text layer of a PDF is read by pypdf in a short lived child process, one per PDF, so one slow PDF cannot hold up the other rows. Three settings in `enrichment/config.py`:

- `NATIVE_TEXT_PROCESSES = 6`: how many PDFs are read at the same time, kept low because the 8 CPU server also runs other programs.
- `NATIVE_TEXT_TIMEOUT = 300`: seconds before the child is killed; the row fails and is not sent to paid OCR.
- `NATIVE_TEXT_MAX_MEMORY_MB = 2048`: address space a child may use; a PDF that needs more is killed instead of the machine.

## Tests

```
uv run python -m unittest discover
uv run ruff check .
```

The unit tests make no network calls and cost nothing.

## Layout

```
main.py                  command line options, logging, builds the API clients
cache_tool.py            command line for cache stats and prune
screen_tool.py           command line for finding out which experts to look for
db_tool.py               command line for the PostgreSQL schema, retention purge and the Grafana reader role
docker-compose.yml       local PostgreSQL on port 5433, Grafana behind the grafana profile
enrichment/              the pipeline code, one job per file
  pipeline.py            the loop: open the sheet, queue rows, process them with workers
  runner.py              worker threads: claim a job, process a row, finish the job
  job_queue.py           runs and jobs in PostgreSQL: create, add, claim, finish, progress, output
  export.py              output rows -> one table -> CSV and one sheet tab per run
  sheet_link.py          read the sheet id and tab from --link
  sheets.py              Google Sheets: list tabs, read rows, create a tab, write a table, append rows
  pdf_text.py            download, strip the amlaw wrapper, child text layer, OCR fallback
  native_text.py         pypdf text layer, also loaded by the child process
  native_text_worker.py  one child process: PDF bytes in, one JSON text object out
  native_text_runner.py  starts the child, limits how many run, kills a time-out
  extract.py             the expert prompt LLM call and checks on its reply
  email_lookup.py        Perplexity lookup and the email_source / email_check flags
  lookup_rules.py        which cases each expert pays to look up (prompts/email_lookup_rules.json)
  format_output.py       one flat output row per attorney
  cache.py               the .cache/ files
  cache_maintenance.py   cache stats and age based pruning
  db.py                  PostgreSQL pool, schema apply, table list
  retention.py           delete texts and answers after 90 days, keep the counts and costs
  screening.py           one sheet row -> the screening request; the reply -> a checked result
  screening_sample.py    the mixed pilot
  screening_run.py       worker threads and cost limits for screening
  screening_store.py     screening results in PostgreSQL
  screening_report.py    the case table and the shortlist of specialties
  screening_experts.py   which of our experts covers a specialty, by job title
  screening_text.py      specialty names in plain form and under their shared name
  screening_staff.py     the experts a screened category's cases are covered by
  hubspot_profiles.py    the HubSpot experts as matchmaker profiles
  not_fit.py             the tab of experts ruled out, with the reason
  steps.py               one job_steps row per finished step, never fails a row
  grafana_reader.py      the read-only grafana_reader role and the three views it may read
  schema.sql             the tables, including job_steps, and the views for Grafana
  run_plan.py            what a run will do per row (new, cached, prompt changed, no pdf) and its rough cost
  llm.py                 OpenRouter client and JSON reply parsing
  prompt_template.py     load prompts and fill {{placeholders}}
  config.py              keys from .env, models, prices, defaults
grafana/                 provisioned data source and dashboards, mounted read-only
prompts/                 expert and lookup prompts
tests/                   one test_*.py file per module in enrichment/
private/                 local notes, never committed (git-ignored)
```
