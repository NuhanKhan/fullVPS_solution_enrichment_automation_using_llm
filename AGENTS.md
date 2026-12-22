# AGENTS.md: engineering rules for this project

This file is the single source of the coding rules. Two engineers follow it:

- **The senior engineer** (Claude Code) reads it through `CLAUDE.md`, which imports it. The senior also keeps the project's decisions, module notes, lessons and status in `CLAUDE.md`.
- **The junior engineer** (DeepSeek in opencode) reads only this file, which opencode loads automatically.

Only the senior edits this file. When a coding rule changes, it changes here and nowhere else.

## For the junior

You are the junior engineer. The senior plans the work and writes your tasks in `tasks/`. Read `tasks/README.md`, then the task you are given.

Do not open `CLAUDE.md`, `private/`, `client_feedback/`, `.env`, `service_account.json` or `.cache/` unless your task tells you to read something specific in one of them. They hold business and client data, and history your task does not need.

## What this project is

A Python pipeline that replaces a set of n8n workflows. It reads complaint PDF links from a Google Sheet, gets each PDF's text (native text first, Mistral OCR if it is a scan), sends the text to an LLM with an expert-specific prompt, extracts attorney and case data, looks up missing attorney emails, and writes the results back to Google Sheets.

It runs rows in parallel worker threads. PostgreSQL holds the cache (finished extracts, OCR texts) and the job queue (`runs`, `jobs`); results stay there until a run is exported to the sheet. It is built to run on a VPS in Docker. Every row-level function stays pure (input in, dict or string out, no globals, no shared state), which is what makes the workers safe.

## RULE ONE: test first, then code

Before adding or changing any functionality, write the tests first. Once what we have and what we want are written down as tests, the function that follows is much better.

The order, every time:

1. **Map what we have.** Read the current code and its tests. Say in a sentence or two what it does today, including the edge cases it already handles.
2. **Map what we want.** List the new or changed behavior as test cases: normal input, edge cases, failure cases (the error value and its step prefix), and any real data case that started the work (a real URL, a real LLM reply, a real sheet row). Put the list in your reply or report, then carry on; do not wait for approval of the list. Stop and ask only when a test case depends on a decision that belongs to the user (the junior asks in `JUNIOR-QUESTIONS.md`).
3. **Write the tests.** Test names say the expected behavior. Run them and see them fail for the right reason (a missing function or a wrong value, not a typo or an import error). A test that passes before the code exists tests nothing.
4. **Write the code** until those tests pass. Then run the whole suite and ruff.
5. **If the code shows the plan was wrong,** change the tests first, on purpose and said out loud, then the code. Never edit a test only to make it pass.

For outside-world functions (HTTP, LLM, Sheets, database, disk): the pure parts they call are written test first as above, and the outside-world part gets a stubbed check (fake client, test database) written before the code, then one real run with the user's approval if it is paid.

A bug fix is the same rule: first a test that reproduces the bug from the real data, see it fail, then fix.

Real test data: build test cases from real shapes (real LLM output, real attorney lists, real OCR text), not only from what the code expects. Real data lives in `.cache/` and in the database and is client case data, so a test copies only the few fields it needs, never whole entries, and never names, emails or sheet ids. The junior uses the fields its task gives it.

## Code style

Follow the style of the user's existing repos exactly.

- `main.py` (and the other root entry points `cache_tool.py`, `db_tool.py`) is thin: parse args, set up logging, build clients, call the code. Nothing else.
- Any piece of logic important enough to break on its own gets its own file and its own `tests/test_*.py`.
- One job per file. If a file needs a second section header to explain itself, split it.
- Standard library first. Only add a dependency when the stdlib version would be painful. Add it with `uv add <pkg>` so it lands in `pyproject.toml` (a package that only works because another one pulled it in is a bug).
- Imports at the top of the file, never inside functions. Sorted (ruff `I001`).
- Explicit over clever: `if/elif` chains and plain `for` loops over nested comprehensions.
- Type hints on function signatures. Not on locals.
- No debug prints left in. Use `logging`.
- Never use em dashes in code, comments, docstrings or log text.
- Functions that talk to the outside world (HTTP, LLM, Sheets, database, disk) catch their own exceptions and return an error value. They do not crash the run: one bad row is logged and skipped.
- Catch the narrowest exceptions that cover outside-world failures (`requests.RequestException`, `HttpError`/`TransportError`/`OSError`, `openai.APIError`, `psycopg.Error`, `OSError`/`JSONDecodeError`), so code bugs still crash loudly. Deliberate exceptions: `pdf_text.py` keeps `except Exception` around `pypdf` and Mistral because both raise many unrelated types, and the worker loop in `runner.py` catches `Exception` around `process_row` so one buggy row cannot stop the other workers.
- Return shape for anything that can fail: a tuple with the error slot last, `(result, None)` on success, `(None, "message")` on failure. Exactly one is filled. The caller checks `if error:`. Known, deliberate variations:
  - A cache or store miss is `(None, None)`, not an error (`load_cached`, `store.load_extract`, `store.load_ocr_text`, `job_queue.get_run`, `job_queue.claim_job` when the queue is empty).
  - Paid calls return their cost as a middle slot, always a number: `chat` -> `(content, cost, meta, error)`, `extract_case` -> `(extract, cost, meta, error)`, `lookup_email` -> `(email, cost, meta, error)` (`meta` is always a dict: who answered and the tokens), `ocr_pdf` -> `(text, pages, error)`. Same pattern as `extract_native_text` -> `(text, page_count, error)`. Cost is filled even when an error follows, because the call was already paid for.
  - `fill_missing_emails(..., lookup_enabled)` returns `(extract, cost, [errors])`, because a failed lookup never fails the row.
  - `process_row` returns `(output_rows, cost)`. It never fails; failures are inside the rows.
- Pure functions (no network, no disk, no database) never use `try/except` and never log. They return the error and the caller logs it, because the caller knows the `row_index`. One exception: JSON parsing (`llm.parse_json_response`), because `json` has no non-raising parser. It catches only `json.JSONDecodeError`.
- Split every module into pure logic and outside-world calls. The pure parts get unit tests with fake data. The outside-world parts are tested against a real service (a local test database, a fake client) or by one real run.
- Clients (Sheets `service`, the Mistral client, the OpenRouter client, the database pool) are built once in `main.py` by a small `get_*` function and passed in as the first parameter. Never built inside a worker function, never built in `config.py`. The Sheets client is not thread safe: only the main thread uses it.
- `logging.basicConfig(...)` lives in the entry points only. Other files just call `logging.info(...)` etc. Never at module level anywhere else.
- Settings and thresholds live in `config.py` as named constants, never as magic numbers inside functions. Secrets come from `.env` and fail loudly at startup when missing.
- Error messages start with the step that failed (`download:`, `strip:`, `native:`, `ocr:`, `prompt:`, `llm:`, `parse:`, `validate:`, `read header:`, `append:`, `db:`, `resume:`, `export:`, `worker:`), so a log line or sheet cell says where it broke.

## Layout

Only entry points and project files are in the repo root. Imports are `from enrichment.<module> import ...`. Tests run from the repo root with `python -m unittest discover` (it recurses into `tests/`, a package). Paths in `config.py` (`prompts`, `.cache`, `output`) are relative to the repo root, so always run from there.

```
main.py                    entry point: args, logging, builds clients and the db pool, runs or resumes a run
cache_tool.py              entry point: JSON cache stats and age based prune
db_tool.py                 entry point: `init` (apply the schema), `import-cache` (copy the JSON cache into PostgreSQL)
docker-compose.yml         local PostgreSQL on host port 5433
enrichment/                the package (empty __init__.py)
  config.py                secrets from .env (fail loudly), then settings
  pipeline.py              open the sheet, select rows, plan, create the run and its jobs, resume; process_row for one row
  runner.py                worker threads: claim a job, process_row, finish the job; shared cost limit
  job_queue.py             runs and jobs in PostgreSQL: create, add, claim (FOR UPDATE SKIP LOCKED), finish, requeue, progress, output
  store.py                 extracts and OCR texts in PostgreSQL (the cache)
  db.py                    connection pool, apply schema.sql, list tables
  schema.sql               the tables: extracts, ocr_texts, runs, jobs
  cache_import.py          one-time import of the old .cache/ JSON files
  cache.py                 the old JSON file cache (kept for cache_tool.py and the import)
  cache_maintenance.py     JSON cache stats and pruning
  export.py                output rows -> one table -> CSV; the table is written to a sheet tab in one go
  sheets.py                list tabs, read a tab into list[dict], create a tab, write a table, append rows
  sheet_link.py            parse the --link (sheet id + tab gid), pick the input tab
  pdf_text.py              download PDF, strip the amlaw wrapper, native text, OCR fallback, cap
  llm.py                   OpenRouter client, one chat call, pure JSON reply parser
  prompt_template.py       load a prompt file, fill {{name}} placeholders, prompt version fingerprint
  extract.py               expert prompt LLM call, validate and clean the reply
  email_lookup.py          email lookup (Perplexity via OpenRouter) for attorneys with no email
  format_output.py         the extract dict -> flat output rows, one per attorney
  run_plan.py              pure: per row status (new / cached / prompt changed / lookup owed), counts, cost estimate, the stop rule
tests/                     test_<module>.py for each module (empty __init__.py)
prompts/experts/           one .txt per expert; the file name is the expert key (--expert). Wording belongs to the user.
prompts/email_lookup_*.txt the email lookup system and user messages
tasks/                     git-ignored: the junior's task files, README.md and TEMPLATE.md
JUNIOR-QUESTIONS.md        git-ignored: the junior's questions and the senior's answers
private/                   git-ignored: client and business notes (never read by the junior)
client_feedback/           git-ignored: client recordings and feedback (never read by the junior)
AGENTS.md                  this file
CLAUDE.md                  the senior's project memory; imports this file
opencode.json              opencode settings: the junior's model
.env / .env.example        secrets (never committed) / the same keys with empty values (committed)
README.md                  setup and usage for whoever runs the pipeline
```

## Testing

```
uv run python -m unittest discover          all tests
uv run python -m unittest tests.test_x      one file
uv run ruff check .                         lint, before every run and every hand-off
```

- Tests first, always (RULE ONE).
- Never nudge code or thresholds just to make one test pass. The test is a sample of the rule: fix the rule.
- Test names say the expected behavior, not the input.
- To prove a test can catch a bug, break the code on purpose in a scratch copy and confirm the test fails.
- Database tests run against a local test database and are skipped when `TEST_DATABASE_URL` is not set. Point it only at a database that exists and holds no real data (`enrichment_test`, or a task's `enrichment_test_NNN`): a missing database does not fail fast, every test waits on the pool and the run hangs.
- To check how the pieces connect without paying, run `process_row` with stub clients (a `SimpleNamespace` whose `chat.completions.create` returns fixed `choices` and `usage.cost`) and a test database.
- Paid calls (OCR, LLM, email lookup) are never part of the test suite. They are run once, on purpose, with the user's approval.
- Ruff codes that stay on purpose, because they conflict with this style: `LOG015` (plain `logging.info` calls), `BLE001` (the deliberate `except Exception` above), `SIM103` (explicit `if` in `needs_ocr`), `PERF402` (explicit loop in `write_rows`). Everything else must be clean.
- Copy numbers (test counts, row counts, costs, timings) from the real output. Never write them from memory.

## Verification

Never confirm a fix by reading a diff. Run the code against the actual failing case and report pass or fail. Then read the real output (the sheet, the CSV, the log, the database rows), not just the exit code: a run that "succeeded" can still contain a useless row that only reading the output reveals.

## Lessons that cost real money (from the n8n version)

Do not relearn them.

- pdfserver.amlaw.com wraps PDFs in an HTML page. Find the first `%PDF` in the bytes and slice from there. Wrapped base64 starts `DQoNCg`, clean starts `JVBERi0`.
- Cap extracted text at 250,000 chars, keep the first 70 percent and the last 30 percent. Apply the same cap to native text and OCR text.
- Every AI call says who may answer it (`provider` rules: allowed US providers, no data retention). A call without rules may go anywhere, at a price that differs by a factor of 6.
- Pin the Mistral OCR model to `mistral-ocr-2512`. The `latest` alias silently moved to a version at double the price.
- One attempt per paid call. No retries on OCR or LLM calls (`LLM_MAX_RETRIES = 0`). A retry can double the bill. One exception (user decision 2026-11-24): an OCR call that Mistral refuses with HTTP 503 (overloaded) may be repeated after a pause.
- Never pay for the same document twice: check the store before OCR or an LLM call.
- One attorney object per email address. First and last name are null unless stated in the document. Never infer a name from an email prefix.
- Legacy prompts fill outreach even for not-fit cases. Neutral readings have none. For document-only prompts (2026-12-19), preserve null outreach for non-fits, missing captions or missing plaintiff counsel. Never invent a line or copy missing contacts between attorneys for these prompts.
- When merging email lookup results back into a row, copy all existing fields and only overwrite the email. Hand-picking fields drops the scoring columns.
- Google Sheets allows about 60 reads and 60 writes a minute. Read a tab once, write in as few calls as possible.
- Prompt output field names must match what `format_output.py` reads. Test this. All rows blank in a column means a mapping bug; some rows blank means source data.
- The output sheet has columns for every expert's specialty fields. Unused columns for a given expert are expected: write empty strings, do not drop them.

## Never

The junior never does these. The senior does them only when the user asks or approves.

- Run paid calls (OCR, LLM, email lookup, `main.py` without `--dry-run`).
- Commit, push, or change git history.
- Edit `.env`, `service_account.json`, `.cache/`, `private/` or `client_feedback/`; the junior also never edits `CLAUDE.md`, this file or any prompt.
- Change a prompt's wording (prompts belong to the user).
- Put client names, contact details, sheet ids or prices in code, tests, logs or commit messages.
- Run `docker compose down -v` or anything else that deletes a database volume.
