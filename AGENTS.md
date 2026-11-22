# AGENTS.md: rules for the junior engineer

You are the junior engineer on this project. The senior engineer plans the work and writes your tasks in `tasks/`. Read `tasks/README.md`, then the task you are given. This file holds the engineering rules; the senior keeps it up to date. Do not edit it.

Do not open `CLAUDE.md`, `private/`, `.env`, `service_account.json` or `.cache/` unless your task tells you to read something specific in one of them. They hold business and client data that your task does not need.

## What this project is

A Python pipeline. It reads complaint PDF links from a Google Sheet, gets each PDF's text (native text first, Mistral OCR if it is a scan), sends the text to an LLM with an expert-specific prompt, extracts attorneys and case data, looks up missing attorney emails, and writes rows back to a Google Sheet. It is moving from one row at a time on a laptop to parallel workers with PostgreSQL on a VPS.

## RULE ONE: tests first, then code

1. **Map what we have.** Read the current code and its tests.
2. **Map what we want.** The task lists the test cases. Add any edge case the code shows you, and say so in your report.
3. **Write the tests.** Test names say the expected behavior. Run them and see them fail for the right reason (a missing function or a wrong value, not a typo or an import error).
4. **Write the code** until those tests pass. Then run the whole suite and ruff.
5. **Never edit a test only to make it pass.** If a test looks wrong, ask in `JUNIOR-QUESTIONS.md`.

A bug fix starts with a test that reproduces the bug.

## Layout

```
main.py                    entry point: argparse, logging setup, builds clients, calls the pipeline. Thin.
cache_tool.py              entry point for cache stats and prune
enrichment/                the package; imports are `from enrichment.<module> import ...`
  config.py                secrets from .env (fail loudly if missing), then settings as named constants
  pipeline.py              select rows, process each row, write results
  sheets.py, sheet_link.py Google Sheets read/write, link parsing
  pdf_text.py              download, strip wrapper, native text, OCR, cap
  llm.py                   OpenRouter client, one chat call, JSON reply parser
  prompt_template.py       load and fill prompts
  extract.py               expert prompt call, validate the reply
  email_lookup.py          email lookup for attorneys without one
  format_output.py         extract dict -> flat output rows
  cache.py                 JSON file cache (being replaced by PostgreSQL)
  run_plan.py              per-row status, cost estimate
tests/                     test_<module>.py for each module
prompts/                   prompt files (wording belongs to the user: never change it)
tasks/                     your tasks
JUNIOR-QUESTIONS.md        your questions
```

Always run commands from the repo root.

## Code style

- `main.py` stays thin: args, logging, build clients, call the pipeline.
- One job per file. Logic important enough to break on its own gets its own file and its own `tests/test_*.py`.
- Standard library first. Add a dependency only when needed, with `uv add <pkg>`.
- Imports at the top of the file, sorted. Never inside functions.
- Explicit over clever: `if/elif` and plain `for` loops, not nested comprehensions.
- Type hints on function signatures, not on locals.
- No print statements. Use `logging`. Only `main.py` calls `logging.basicConfig`.
- Never use em dashes in code, comments, docstrings or log text.
- Settings and thresholds go in `config.py` as named constants, never as magic numbers.
- Clients (Sheets, Mistral, OpenRouter, the database pool) are built once in `main.py` by a `get_*` function and passed in as the first parameter. Never built inside a worker function or in `config.py`.
- Return shape for anything that can fail: a tuple with the error last, `(result, None)` on success, `(None, "message")` on failure. Paid calls put their cost in the middle: `(result, cost, error)`, cost filled even when an error follows.
- Error messages start with the step that failed: `download:`, `strip:`, `native:`, `ocr:`, `prompt:`, `llm:`, `parse:`, `validate:`, `db:`, `export:`.
- Functions that talk to the outside world (HTTP, LLM, Sheets, database, disk) catch the narrowest exceptions that cover outside failures and return an error value. They never crash the run: one bad row is logged and skipped.
- Pure functions (no network, no disk, no database) never use `try/except` and never log. They return the error and the caller logs it.
- Split every module into pure logic (unit tested with fake data) and outside-world calls (tested against a real service: a local test database, or one real run approved by the user).

## Testing

```
uv run python -m unittest discover          all tests
uv run python -m unittest tests.test_x      one file
uv run ruff check .                         lint
```

- Ruff codes that stay on purpose: `LOG015`, `BLE001` (in `pdf_text.py`), `SIM103`, `PERF402`. Everything else must be clean.
- Database tests run against a local test database and are skipped when `TEST_DATABASE_URL` is not set. Never point tests at a database that holds real data.
- Copy numbers in your report from the real output. Never write a test count or a timing from memory.
- Real test data: if a task needs real shapes, the task gives you the few fields to use. Never copy whole cache entries into tests.

## Lessons that cost real money

- One attempt per paid call: no retries on OCR or LLM calls (`LLM_MAX_RETRIES = 0`). A retry can double the bill.
- Never pay for the same document twice: check the store before OCR or an LLM call.
- Pin the OCR model (`mistral-ocr-2512`).
- One attorney per email address. Never invent a name from an email.
- Every output row gets an outreach one-liner, including not-fit cases.
- Google Sheets allows about 60 reads and 60 writes a minute: read a tab once, write in as few calls as possible.

## Never

- Run paid calls (OCR, LLM, email lookup, `main.py` without `--dry-run`) unless the task says paid calls are allowed.
- Commit, push, or change git history.
- Edit `.env`, `service_account.json`, `.cache/`, `private/`, `CLAUDE.md`, this file or any prompt.
- Put client names, contact details, sheet ids or prices in code, tests, logs or commit messages.
