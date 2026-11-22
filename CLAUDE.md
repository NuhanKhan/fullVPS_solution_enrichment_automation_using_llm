# CLAUDE.md

## RULE ZERO: keep this file current (most important instruction)

This file and `private/CLAUDE-private.md` are the only memory that survives between Claude sessions. Anything not written in one of them is lost.

**Two files, split 2026-11-22 (user decision):** this file is pushable to GitHub and holds engineering only: rules, code, decisions, lessons, engineering status. Everything about the client goes in `private/CLAUDE-private.md` (git-ignored): names, contact details, contract and fees, meeting content, sheet ids, real case and attorney names, business status. Read both at the start of every session. Before writing here, ask: would this be fine on a public GitHub page? If not, it goes in the private file.

The private notes are loaded automatically through this import (it does nothing on a machine without the file):

@private/CLAUDE-private.md

- Every change to code, prompts, config, the sheet, or the plan gets recorded here in the same session it happens, before the session ends. Not "later".
- Every lesson learned (a bug and its cause, a library quirk, a cost surprise, a better way of doing something, a decision and why it was made) gets recorded here.
- Every mistake an agent makes and later corrects gets recorded here, by whichever agent finds it (main session or subagent), in the same session as the fix (user decision 2026-10-11). Small or embarrassing ones too: they are the ones most likely to be repeated. Three parts, every time:
  - **What went wrong:** what was done, and what it caused (wrong rows, money spent, a test that proved nothing).
  - **The fix:** what was changed, and where.
  - **Why it matters:** the rule that stops it happening again.
  Put it under "Lessons from this rewrite". If the mistake shows that a rule in this file was wrong or missing, fix that rule too.
- Every decision the user makes in conversation (answers to questions, preferences, approvals) gets recorded here if it affects future work.
- When something here turns out to be wrong or outdated, fix or delete it. Never leave two versions of the truth.
- Update the "Status and open items" section at the end of every working session, so the next session knows exactly where things stand.
- Write facts, not narration. Say what is true now and why, with real numbers where they exist.

## Engineering rules: AGENTS.md

The coding rules live in `AGENTS.md`, the single source for both engineers (user decision 2026-11-22): RULE ONE (tests first), what the project is, code style, layout, testing, verification, the money lessons from the n8n version, and the never list. The junior reads it directly; it is imported here so the senior follows the same text. When a rule changes, change it in `AGENTS.md` only, never copy it back here.

@AGENTS.md

## Working agreements with the user

- **Ask before every paid run** (OCR, extract LLM, email lookup, end to end runs). Say what will run and roughly what it costs. Free checks (downloads, native text, reading the sheet, unit tests, OpenRouter's public model list) need no approval.
- **Ask before outward changes to the Google Sheet** other than the pipeline appending to `Output` (deleting rows, creating tabs, editing `Final`). Look at the exact target first.
- **Prompts belong to the user.** Placeholder syntax can be converted, but wording changes need approval. Suggest prompt improvements, do not apply them silently.
- When a decision is genuinely the user's (names, tabs, which model, what to pay for), ask with concrete options and a recommendation. Otherwise pick the sensible default and say so.
- Commit only when the user asks. There is one commit so far (`10f39eb A: First Commit`, made by the user). Before every commit, check `git status --short --ignored` so no secret or `.cache/` file is staged.

## How we work: senior and junior engineers

Set up 2026-11-22 (user decision).

- **Senior engineer: Claude Opus 5.5** (this agent). Plans, splits the work into tasks, writes the tests list for each task, answers the junior's questions, reviews the junior's work, and keeps this file. The senior does not do the building work itself unless the user asks.
- **Junior engineer: DeepSeek `deepseek/deepseek-v4.1-flash`** on OpenRouter. Does the building work, one task at a time. The user said "Deepseek Flash 4.11"; no 4.11 exists on OpenRouter (checked 2026-11-22), so this is taken as v4.1 Flash. The newer snapshot `deepseek/deepseek-v4.1-flash-1017` also exists ($0.15 / $0.60 per million in/out, vs $0.05 / $0.20 for v4.1-flash). User confirmed 2026-11-22: the newer `deepseek/deepseek-v4.1-flash-1017` is the junior. The junior runs in **opencode** (user decision 2026-11-22; installed at `~/.opencode/bin/opencode`, v2.3.2), set by `opencode.json` in the repo root to `openrouter/deepseek/deepseek-v4.1-flash`.
- **`AGENTS.md`** (repo root): the junior's rules, which opencode loads automatically. Engineering rules only (RULE ONE, code style, layout, testing, money lessons, the never list), no client or contract data, because everything the junior reads is sent to OpenRouter. It tells the junior not to open `CLAUDE.md`, `private/`, `.env`, `service_account.json` or `.cache/`. Since 2026-11-22 `AGENTS.md` is the single source of the coding rules and this file imports it. Safe for git (no client data), but not committed yet.
- The user picks which task the junior does first (user, 2026-11-22). The senior writes the tasks and proposes an order.
- **The user** makes every decision that is genuinely theirs (see Working agreements) and approves paid runs.
- **`tasks/`** (git-ignored, local only): one file per task, `NNN-short-name.md`, made from `tasks/TEMPLATE.md`. `tasks/README.md` is the junior's how-to. A task says the goal, context, files, the tests to write first, when it is done, what is out of scope, and whether paid calls are allowed. Statuses: `open`, `in progress`, `blocked`, `done, waiting for review`, `closed` (only the senior closes).
- **`JUNIOR-QUESTIONS.md`** (repo root, git-ignored): the junior asks here instead of guessing, and marks the task `blocked`. The senior answers in the same file. Questions are never deleted.
- **This file** stays the senior's record. Every engineering decision goes into "Engineering decisions" below with its reason, what changes and what stays. The junior reads this file but does not edit it.
- Both are git-ignored because tasks and questions can mention client work (user rule: nothing about the client goes to GitHub). If the user later wants them in git, they must first be checked for client names, contact details, sheet ids and fees.

## Engineering decisions

One entry per decision, newest at the bottom. Format: **date, decision.** Why. What changes. What stays the same. (Decisions made before 2026-11-22 are recorded in the sections above and in Status; they are not copied here.)

- **2026-11-22, senior/junior workflow.** Why: the user wants Opus to plan and review while a cheaper model does the building work. Changes: new `tasks/` folder (README, TEMPLATE), new `JUNIOR-QUESTIONS.md`, both git-ignored; this section and "How we work" added. Stays: RULE ZERO, RULE ONE, code style and working agreements apply to the junior's work exactly as before; commits and pushes still only when the user asks.
- **2026-11-22, the junior gets its own rules file (`AGENTS.md`) and never reads CLAUDE.md.** Why: opencode sends what the junior reads to OpenRouter/DeepSeek, and this file holds contract terms, fees and client contact details. A short file is also cheaper per request. Changes: `AGENTS.md` and `opencode.json` added; `tasks/README.md` points to `AGENTS.md`. Stays: this file is still the full record; tasks carry whatever context a job needs.
- **2026-11-22, first system to build: Google Sheets in and out, PostgreSQL in between, parallel workers, on the VPS, Mistral OCR kept for now (user decision).** Why (user): test parallel runs, which have never been tried, before the OCR switch; Mistral stays "for 2 or 3 days at max" before the OCR work starts. Input and output stay Google Sheets for now and change later. Engineering choices by the senior: (a) PostgreSQL holds the cache (`extracts` keyed by expert + url, `ocr_texts` keyed by url) instead of `.cache/` JSON files, so workers and the VPS share one store; the existing 1,835 entries and 88 OCR texts are imported once, so nothing is paid twice. (b) PostgreSQL is also the job queue (`runs`, `jobs`, `FOR UPDATE SKIP LOCKED`), no Redis; a crashed run is resumed by requeueing stale `working` jobs. (c) Workers are threads in one process (`ThreadPoolExecutor`, default 10), because the work is waiting on HTTP; the Sheets client stays in the main thread only (not thread safe). (d) Output: the user asked to upload the whole result at once instead of every 10 rows. Each run is written as one table to a NEW tab in the input sheet, `Output run <id>` by default, plus a CSV in `output/run_<id>.csv`; a new tab because the service account has no Drive storage and cannot create new spreadsheets. Results wait in the database until the export, so a crash loses nothing and `--export RUN_ID` can redo it. (e) Deployment: Docker compose (app + `postgres:17` with a named volume) on the existing Ubuntu VPS, secrets mounted not baked in, nightly `pg_dump`. Changes: tasks 001 to 007 written (`tasks/`): 001 Postgres + schema, 002 cache in Postgres + import, 003 job queue, 004 parallel runner, 005 export to sheet, 006 Docker + VPS, 007 first paid parallel test (senior with the user). Order by dependency: 001, then 002 and 003 (either order), 004, 005, 006, 007. Stays: the per-row logic (`process_row`, extract, email lookup, format_output), the prompts, Mistral OCR, one expert per run, the cost rules (one attempt per paid call, `--max-cost`, `--dry-run`). "Out of scope for now" below is superseded for async, VPS deploy and queue mode.
- **2026-11-22, CLAUDE.md becomes pushable; client notes move to `private/CLAUDE-private.md` (user decision).** Why: the user wants CLAUDE.md on GitHub eventually, and the user's rule is that nothing about the client goes there. Changes: the Status log up to 2026-11-22, the real sheet ids and tabs, the service account address, and real case, attorney and meeting details moved to the private file (git-ignored, loaded through an `@private/CLAUDE-private.md` import); a few lines were made generic (client name, the user's name, case names in the cache and lesson notes); `CLAUDE.md` removed from `.gitignore`. A full pre-split copy is `private/CLAUDE.full-backup-2026-11-22.md`; a line-by-line check found nothing lost. Stays: every rule, decision, module note and lesson. Rule from now on: client details are written only in the private file, and CLAUDE.md is grepped for client names, fees, sheet ids and emails before every commit.
- **2026-11-22, AGENTS.md is the single source of the coding rules; CLAUDE.md imports it (user decision).** Why: RULE ONE, code style, testing and the money lessons were written in both files, so a change in one could leave the junior following an old rule. Changes: AGENTS.md rewritten for both readers (a "For the junior" section; layout, code style and error prefixes updated to the current modules: `runner.py`, `job_queue.py`, `store.py`, `export.py`, `db:`/`resume:`/`export:`/`worker:`); CLAUDE.md lost its RULE ONE, What this is, Code style, layout tree, Testing, Verification and n8n-lessons sections and gained `@AGENTS.md`; the Layout section's GitHub/.gitignore/README rules stay here as "Repository, .gitignore and GitHub". CLAUDE.md went from 574 to about 465 lines. Pre-change copy: `private/CLAUDE.before-agents-import-2026-11-22.md`. Stays: RULE ZERO, decisions, module notes, lessons, status. The junior still does not read CLAUDE.md (size, history, and the private import).
- **2026-11-22, weekly runs are driven by the client's job board (user decision; design by the senior, the user asked for it).** Why: the client already plans each week as a tab with one row per expert (`EXPERT | FILE | STATUS | Deadline`), FILE linking to that expert's input sheet; `NOT STARTED` means enrichment has not started and `IN PROGRESS` means it has (user). Design: `main.py --board <week tab link>` picks the `NOT STARTED` rows whose expert is in `prompts/expert_map.csv`, runs at least 5 files at once (`--files`, default 5, each with its own `--workers`, default 5), everything goes into PostgreSQL first and each file is uploaded once when complete (user: "first do it all in Postgres, and then later upload the CSV"): CSV in `output/` and a tab `Output` inside the expert's own input sheet (falls back to `Output run <id>` if `Output` already has data). The board stays live: STATUS keeps the client's exact words (`NOT STARTED` -> `IN PROGRESS` at start -> `DONE`, or `ERROR`), and two columns are added after the last header, `Progress` (`run <id>: done/rows`, at most every 25 jobs) and `Output` (link to the finished tab). The count goes in its own column, not in STATUS, because STATUS's exact words carry meaning for the client. One shared `--max-cost` for the whole board. One Sheets service per file thread (the client is not thread safe). Built as task 009 (junior), worktree `.worktrees/009`, test database `enrichment_test_009`. `prompts/expert_map.csv` (board label -> prompt key) is the senior's; on 2026-11-22 it lists only the 8 board experts whose prompt matches the production n8n workflow (committed as `d9327fb Q:` because a worktree only has committed files; expert names are not proprietary). `Al Vangura - Back Spine Low Impact` -> `al_vangura_motor_vehicle` is a guess (the index lists only an "MVA" workflow for him), to be confirmed by the user. Blockers before a real board run: the client must share his input-sheet folder and the board with the service account as Editor (403 on all 40 files on 2026-11-22), and the production prompts for the other experts must be imported from n8n (most production workflow ids differ from the 2026-10-11 imports; about 15 board experts have no prompt here at all), which needs "Available in MCP" switched on for those workflows.
- **2026-11-22, expert prompts are faithful copies of production n8n (user decision "a").** Why: our results must match what n8n produces for the side-by-side check and the handover; prompt wording belongs to the client's team. How: all 153 n8n workflows exported read-only on the VPS (`n8n export:workflow --backup` in the n8n container, user approved; server and scratch copies removed afterwards); per expert the copy seen running in November, else the newest "[Sub-workflow]"/"(Form Trigger)" copy (list in the private notes); the `chainLlm` node text taken word for word, only `{{ $json.pdf_text }}` -> `{{pdf_text}}` and `{{ $json.random_template }}` -> `{{opener_number}}`. Result in worktree `.worktrees/010` (branch `task/010`, not committed yet): 41 prompts, 28 changed, 10 new (Berkowitz, Stolzberg, Somal, Kingsbery, Chamberlin, Paul Johnson, Voltaire, Elevators & Escalators, Richard Brue hospitalist, Jim Wheeler OBGYN), 2 identical (Ariel, Kevin Meier: production had adopted our October text); Dardashti untouched (its workflow uses an OpenAI node). This replaces the 2026-10-11 wording fixes the user had approved for our copies. `prompts/expert_map.csv` in the worktree maps 35 board labels; left unmapped: Doug Seeman, Kenneth Solomon, John Bornsworth (no workflow), George Miller General Surgery (no separate workflow; ask), and Ron Berman (his production prompt is the generic MEDILEX medical prompt, never mentions dogs: a live production bug, user to decide). Assumptions to confirm: the three Ariel board rows all use the one Ariel prompt; "Al Vangura - Back Spine Low Impact" uses the MVA prompt (its production workflow's default input tab is "Al Vangura - Back/Spine - Final"). Breaks 10 house-style prompt tests (expected); task 010 (junior) fixes `build_extract_prompt` for prompts without `{{opener_number}}` (about half; `fill_template` refuses an unused value) and splits the prompt tests into hard runtime requirements plus an explicit `PRODUCTION_DEVIATIONS` allowlist. Later task: n8n's post-processing parity (one-liner backfill, firm phone/address sharing, email lookup for every attorney regardless of fit). Cache effect: every changed prompt has a new version, so cached answers for those experts are "prompt changed"; the board leaves such files NOT STARTED unless run with `--redo-changed`. Task 010 CLOSED (committed `a937f86 S:` on `task/010`, scanned clean, merges cleanly; NOT merged yet): `build_extract_prompt` passes `opener_number` only when the template uses it; prompt tests split into hard runtime requirements (fill, no `$json`, schema found after any "return ... structure/json" heading, `attorneys` list with the five keys, every schema field reaches an output column) and an exact `PRODUCTION_DEVIATIONS` allowlist of house-style quirks (37 prompts listed; Ariel, Kevin Meier, Dardashti, Veronica Carullo have none); 312 tests; all 41 prompts build. One prompt edit, user decision via the junior's Q1: production Prison Medicine returned `plaintiff_attorneys`, which fails every row (`validate: attorneys is missing`), renamed to `attorneys`, no wording changed. User said go: `main` fast-forwarded to `a937f86` (the superseded uncommitted 4-expert map edit on `main` was discarded first), 312 tests pass, worktree, branch and `enrichment_test_010` removed. Task 011 written and set up (`.worktrees/011`, branch `task/011`, `enrichment_test_011`): n8n output parity, i.e. the deterministic one-liner fallback (blank/unusable detection, opener by `row_index % 2`, issue fields then suit then generic, per-expert openers/tail/generic text in a new `prompts/oneliner_fallbacks.json`, Berkowitz angle-by-suit style), shared firm phone/address per normalized address plus complaint-wide fill, and `EMAIL_LOOKUP_SCOPE` (`fit_only` default, `all_named` = n8n behaviour; costs money, user decides). After 011 the senior fills the per-expert fallback text from n8n's "Format Final Output" nodes (a new read-only export). Task 011 CLOSED (committed `20da7da T:` on `task/011`, scanned clean, merges cleanly; NOT merged yet): `enrichment/oneliner_fallback.py`, `enrichment/firm_contacts.py`, `pipeline.correct_extract` (fallback + contact sharing on fresh extracts, before the lookup and the cache; fallback sets `extract_warning` = `outreach_one_liner was blank, filled from the fallback`), `prompts/oneliner_fallbacks.json` (only `default` so far; Berkowitz angle keys are the raw `nature_of_suit`, trimmed, lower-cased), `EMAIL_LOOKUP_SCOPE` (`fit_only` default); 339 tests. Answers cached before 011 are not corrected at reuse time. Next for the senior after the merge: fill the per-expert fallback entries from n8n's "Format Final Output" nodes (new read-only export) and validate the file with a script (a malformed entry would only fail at row time). User decisions still open: `N/A` instead of blank cells (n8n writes `N/A`), lookup model `sonar` vs n8n's `sonar-pro`, the lookup scope, Ron Berman, George Miller General Surgery, the Ariel and Al Vangura mapping assumptions.
- **2026-11-22, user answers on the parity questions.** Email lookup: only on fit cases (`EMAIL_LOOKUP_SCOPE = "fit_only"`, user: "we should do only fit ones"), model stays `perplexity/sonar` (user: the basic model is good enough; n8n uses `sonar-pro`). Empty cells stay blank, not `N/A` (user: blank means "couldn't find it"). Ron Berman is a dog expert: production's Ron Berman workflow runs the generic MEDILEX medical prompt (a production bug, to be reported to the client's team), so `ron_berman_dog_behavior.txt` was restored to our 2026-10-11 dog-behavior prompt (from `330f204`) and is NOT a faithful copy; its allowlist entry was removed, and MEDILEX lost its `not_a_near_copy` quirk (it was only a near copy of the old Ron Berman text). George Miller is the surgeon on both board rows: "Dr. George Miller - General Surgery" also maps to `george_miller_surgical_oncology` (the only George Miller workflow; its fit rules are surgical-oncology specific, so general-surgery cases may score not_fit, as in n8n). Al Vangura confirmed: "Back Spine Low Impact" = the MVA prompt, "Product Liability" = the product-liability prompt. `prompts/expert_map.csv` now maps 37 board labels (unmapped: Doug Seeman, Kenneth Solomon, John Bornsworth: no workflow). The three Ariel rows use the one Ariel prompt (user confirmed). 312 tests pass.
- **2026-11-22, junior model is `deepseek/deepseek-v4.1-flash-1017` (user).** Changes: `opencode.json`, `tasks/README.md`. Stays: the pipeline's own `EXTRACT_MODEL` is unchanged (`deepseek-v4.1-flash`); this is only the coding agent.
- **2026-11-22, several juniors at once in git worktrees (user idea).** Why: independent tasks (002 and 003, and parts of 005 and 006) can be built at the same time and merged. How: the senior makes `.worktrees/NNN` on branch `task/NNN` from `main` (`.worktrees/` is git-ignored); one opencode session per worktree; each uses its own test database (`enrichment_test_NNN`) because tests drop tables; `tasks/` and `JUNIOR-QUESTIONS.md` stay only in the main folder and are reached at `../../`; `.env` is found by python-dotenv walking up to the main folder. The junior never commits; the senior reviews, commits on the task branch and merges into `main` when the user agrees. Consequence: a worktree only has committed files, so `AGENTS.md`, `opencode.json` and the `.gitignore` changes must be committed before the first worktree is made. Stays: 001 runs alone in the main folder, since everything depends on it.

## Repository, .gitignore and GitHub

The folder layout is in AGENTS.md. What may be committed and pushed:


Clarified by the user 2026-11-14: expert names and the expert prompts are NOT proprietary and may stay in git; the deals with the client (fees, contract terms, meeting content) ARE. The user plans to make the GitHub repo private later. What may go to GitHub (user rule, 2026-11-14): never client personal information (names, contact details, sheet ids, meeting content) and never what we charge the client (fees, contract terms). Those live only in `private/` and this file. Before every commit, grep the staged files for client names, `$` amounts and sheet ids. Found and replaced on 2026-11-14 in tests: the real test sheet id (now a fake id), client tab names, and an opposing attorney's name in a comment. The real sheet id, those names and the author email remain in the already-pushed history (commits `10f39eb`, `b155a73`); rewriting history was not done (user's call).

`.gitignore` (rewritten 2026-10-08, user request):

- Secrets under any name: `.env`, `.env.*` (but `!.env.example` stays committed), `service_account.json`, `*service_account*.json`, `*service-account*.json`.
- Pipeline data: `.cache/` (it holds client case data), `output/`, `*.tmp`, `*.log`.
- `private/` (2026-11-14): replaces the separate `meeting/`, `plan.md` and `build_plan.md` entries. Holds client call recordings, transcripts and notes, contract/pricing notes and internal plans.
- Claude Code: `.claude/` only. `CLAUDE.md` was ignored until 2026-11-22; it is now meant to be committed (user decision), after the client content moved to `private/CLAUDE-private.md`. Until its first commit it still has no history: edit carefully, never delete sections wholesale. `private/CLAUDE-private.md` is never committed, so the same care applies to it forever. Before every commit that includes CLAUDE.md, grep it for client names, fees, sheet ids and emails.
- Tool caches and editors: `.ruff_cache/`, `.vscode/`, `.idea/`, `.DS_Store`, `Thumbs.db`.
- `tasks/` and `JUNIOR-QUESTIONS.md` (2026-11-22): the senior/junior workflow files, local only.
- Committed: all `.py` files, `prompts/`, `pyproject.toml`, `uv.lock`, `.python-version`, `.env.example`, `.gitignore`, `README.md`.

README.md rules: it is committed and may be shared, so no client names, no sheet ids, no service account address, no keys. Keep it in step with the code: when an option, column, prompt placeholder or default changes, update README.md in the same session as this file.

## Secrets

All keys come from `.env` via `python-dotenv`. Fail loudly at startup if any are missing. `config.py` loads `.env` once, so no other file calls `load_dotenv()`.

```
OPENROUTER_API_KEY=
MISTRAL_API_KEY=
GOOGLE_SERVICE_ACCOUNT_JSON=path/to/service_account.json
```

There is no `GOOGLE_SHEET_ID` any more (removed 2026-10-08, user request: no hardcoded sheet). The sheet comes from `--link` on every run. A leftover `GOOGLE_SHEET_ID` line in `.env` is ignored and can be deleted.

One key, `OPENROUTER_API_KEY`, covers both the extract LLM and the Perplexity email lookup. There is no separate Perplexity key (user decision 2026-10-08: OpenRouter has all the models).

`config.py` has two sections: secrets at the top (each one `os.getenv` plus an `if not` check that raises `ValueError`), plain settings at the bottom:

```
DOWNLOAD_TIMEOUT = 30
MIN_CHARS_PER_PAGE = 100
MAX_TEXT_CHARS = 250000
MISTRAL_OCR_MODEL = "mistral-ocr-2512"
MISTRAL_OCR_COST_PER_PAGE = 0.002
SHEETS_BATCH_SIZE = 500
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
EXTRACT_MODEL = "deepseek/deepseek-v4.1-flash"
EMAIL_LOOKUP_MODEL = "perplexity/sonar"
LLM_TIMEOUT = 180
LLM_MAX_RETRIES = 0
EMAIL_LOOKUP_FITS = ("strong_fit", "possible_fit")
GENERIC_EMAIL_PREFIXES = ("info", "contact", "office", ...)
FIRM_NAME_STOPWORDS = ("the", "and", "law", "firm", "llc", ...)
OUTPUT_TAB = "Output"
COMPLAINT_LINK_COLUMN = "Complaint Link"
WRITE_EVERY_ROWS = 10
PROMPTS_DIR = "prompts"
CACHE_DIR = ".cache"
CACHE_MAX_AGE_DAYS = 90
OCR_CACHE_DIR = ".cache/ocr"
ESTIMATED_COST_PER_ROW = 0.012
```

## Models and costs

- Extract: `deepseek/deepseek-v4.1-flash` (user choice 2026-10-08, the latest flash). OpenRouter price: $0.30 per million input tokens, $1.20 per million output. That is 10x the input price of `deepseek-v4-flash` ($0.03). About $0.005 for a typical 45k char complaint, about $0.02 for a full 250k char one. Sent with `response_format={"type": "json_object"}`. Prices have moved since: on 2026-11-09 OpenRouter listed `deepseek-v4.1-flash` at $0.051 in / $0.567 out per million, and `deepseek/deepseek-v4.1-flash-1017` (a newer snapshot, not yet used here) at $0.006 in / $0.50 out, `:batch` $0.011 / $0.20. Recheck with the models list before quoting a price.
- Self-hosting `DeepSeek-V4.1-Flash-1017` (looked up 2026-11-09 for the client's request): 763B parameters (Hugging Face card), FP8 weights, so about 760 GB of weights alone. Needs one 8x H200 node (8 x 141 GB); 8x H100 (640 GB) is too small. Rented H200s cost about $2.09 to $5.29 per GPU-hour (Nov 2026 price sites), so about $12,000 to $31,000 a month running all the time, or about $1,700 a month for 2 hours a day on demand. Through OpenRouter it is roughly $0.001 to $0.003 per complaint (estimated, token counts are not logged), so self-hosting only pays off at millions of complaints a month. CPU plus large RAM (the "no GPU" setups in videos) does run it, but those demos use short chat prompts; our input is 10k to 60k tokens per complaint, and CPUs read input slowly, so an estimated 10 to 40 minutes per complaint, one at a time. Too slow for the client's faster turnaround (estimate, not measured). User decision 2026-11-09: self-hosting the model is dropped; the LLM stays on OpenRouter. Do not propose it again unless volume reaches millions of complaints a month.
- Email lookup: `perplexity/sonar` (user choice, cheapest web search model). Sent without JSON mode, the reply is parsed leniently.
- OCR: `mistral-ocr-2512`, pinned. $2 per 1,000 pages on the standard API (`MISTRAL_OCR_COST_PER_PAGE = 0.002`; batch API is $1 per 1,000, not used). A 54 page scan is about $0.11.
- Reasoning stays ON for the extract model (user decision 2026-10-08): judging expert fit needs it. Some documents cost more than others because of it, which is accepted as long as the variation stays within about 10 percent of run cost. Do not propose turning reasoning off again.
- Real cost of a full run: the ER sheet (248 complaints, 78 fits, 24 lookups) cost about $1.90, about $0.008 per complaint (user's figure, 2026-10-08).

How cost is measured (built 2026-10-08, user request):

- OpenRouter puts the dollar cost in every response at `response.usage.cost`, by default, no extra request option needed (checked with a free `:free` model). `llm.reply_cost(usage)` reads it, 0.0 when missing. A request that raises returns no usage, so it counts as 0.0.
- Mistral OCR reports `response.usage_info.pages_processed` but no price, so OCR cost is `pages * MISTRAL_OCR_COST_PER_PAGE`.
- `get_pdf_text` returns `cost` in its dict. `process_row` adds PDF, extract and lookup cost, logs `row N: cost $0.0123`, stores it in the cache entry. A cache hit costs 0.0.
- The run summary (`done: {...}`) has `cost_usd`, and every batch write logs the total so far.
- Cost is NOT written to the output sheet: that sheet is the client's.
- The OpenRouter key is shared with other projects, so its dashboard totals and `/api/v1/key` usage cannot be used to price this pipeline. Use the logged `cost_usd`.
- `LLM_MAX_RETRIES = 0`: the OpenAI SDK retries twice by default, which can double a bill. One attempt per paid call, same rule as OCR.
- Check a model id and its price for free: `curl -s https://openrouter.ai/api/v1/models` and filter by id. Do this before changing a model name, ids are not guessable (`deepseek-v4.1-flash`, not `deepseek-4.1-flash`).

## The Google Sheet

How a run finds its sheet (built 2026-10-08, user request):

- `--link` is required. Paste the Google Sheets URL from the browser address bar. The sheet id is read from `/spreadsheets/d/<id>` (also `/spreadsheets/u/1/d/<id>`), and a bare sheet id is accepted too.
- Input tab, in priority order: `--input-tab` if given, else the tab in the link (`gid=` in the query or after `#`, it is the tab that was open when the link was copied), else the first tab of the sheet.
- Output goes to `--output-tab` (default `Output`) in the same sheet, created if missing. Input and output tab must differ (a link copied while on `Output` is refused).
- "Link" now always means the sheet link. The PDF column is `COMPLAINT_LINK_COLUMN` (renamed from `LINK_COLUMN` to avoid the clash).
- The service account must have access to the sheet. Its address is `client_email` in `service_account.json`. Share each new sheet with it as Editor. If it cannot open a sheet, the error names this address. Google answers 403 `PERMISSION_DENIED` for a real sheet that is not shared with the service account, and 404 for a sheet id that does not exist. Fix for 403: share the sheet with the service account as Editor (Editor, because the run creates and writes the `Output` tab).

The real sheets (ids, tab ids, what they contain) are client data and live in `private/CLAUDE-private.md`.

- The PDF link column is `Complaint Link` (with a space and capitals), not `complaint_link`. It lives in `config.COMPLAINT_LINK_COLUMN`.
- Real input tabs carry the legal data site's columns (`Radar Link`, `Complaint Link`, `Case Name`, `Plaintiff Attorney`, ...). Formsite links in `Complaint Link` fail at `strip:` by design. A header can start with a BOM (`\ufeffRadar Link`), harmless since only `Complaint Link` is read.

## The row dict

Every module agrees on this shape. Do not add fields in one module without updating `format_output.py` and this section.

Input row from the sheet:

```
{
  "row_index": int,
  "Complaint Link": str,
  ...any other columns as is...
}
```

Keys are the sheet headers exactly as written. `row_index` is the real sheet row number, so the first data row is 2. Every header is always present as a key; missing cells become `""`.

`sheets.py` returns every row as is, blank ones included. It does not decide what is useful. `pipeline.py` decides which rows to skip through `should_process(row, link_column)`: the link must start with `http`.

After `pdf_text.py`:

```
{ "text": str, "source": "native" | "ocr", "error": str | None, "cost": float }
```

All four keys are always present. `cost` is the OCR cost, 0.0 for native text and on failure. On failure: `text` is `""`, `source` is `""`, `error` says which step failed, prefixed `download:`, `strip:`, `native:` or `ocr:`. On a cache hit the pipeline rebuilds this dict with the original `source`, so `ocr_used` stays true for cached OCR rows. There is no `"cached"` source.

After `extract.py` (field names come from the expert prompt, the prompt is the source of truth):

```
{
  "attorneys": [
    { "first_name": str | None, "last_name": str | None, "email": str | None,
      "phone": str | None, "address": str | None }
  ],
  "plaintiff_firm": str | None,
  "case_name_short": str,
  "summary": str,
  "claim_amount": str | None,
  "nature_of_suit": str,
  "expert_fit": "strong_fit" | "possible_fit" | "not_fit",
  "fit_reason": str,
  "confidence_score": int,
  "primary_technical_issue": str | None,
  "outreach_one_liner": str,
  ...any other expert specific fields...
}
```

There is no per attorney `firm`, no `case_name`, no `case_summary` (an older draft of this file had them; the real prompt does not).

`validate_extract` also adds `extract_warning`: `None`, or why the one-liner is unusable (`outreach_one_liner is blank`, `outreach_one_liner still contains [CASE_NAME]`).

After `email_lookup.py`, every attorney also has:

- `needs_email_search` (bool): email was missing after extraction.
- `search_query`: the user message sent to Perplexity, `""` if no lookup ran.
- `email_source`: `document` (the complaint gave it), `lookup` (Perplexity found it), or `""` (no email).
- `email_check`: only for `lookup` emails, else `""`. One of `generic inbox` (local part is in `GENERIC_EMAIL_PREFIXES`, checked first), `no firm to compare` (no `plaintiff_firm`, or only common words), `domain matches firm` (a firm name word of 3+ letters, minus `FIRM_NAME_STOPWORDS`, appears in the domain), `domain does not match firm`. A flag for review, nothing is rejected.

Output rows are flat dicts, one per attorney, keys matching the output sheet headers. Default output columns, in order:

```
row_index, expert, complaint_cell_value, pdf_url, pdf_downloaded, download_error, extract_error, extract_warning,
ocr_used, attorney_first_name, attorney_last_name, attorney_email, attorney_phone, attorney_address,
plaintiff_firm, case_name_short, summary, claim_amount, nature_of_suit, expert_fit,
fit_reason, confidence_score, primary_technical_issue, outreach_one_liner,
needs_email_search, search_query, email_source, email_check
```

`extract_warning`, `email_source`, `email_check` were added 2026-10-08. On an existing `Output` tab they are appended at the end of the header (existing columns never move), with a "New column added" warning each, which is expected that one time.

- `expert` (added 2026-10-08): which prompt produced the row, since the output sheet is shared across experts.
- `extract_error` (added 2026-10-08): set when the LLM step failed and nothing usable came back.
- `extract_warning` (added 2026-10-08): the data was kept but something in it is off (today only the one-liner). Not a failure, not counted in `failed`, counted in `warnings`. The row is cached like any good row.
- `download_error` holds any `pdf_text` error (`download:`, `strip:`, `native:`, `ocr:`). `pdf_downloaded` is `FALSE` for `download:` and `strip:` errors.
- Any extract field not in this list is appended after it, so a new expert field is never dropped silently.
- A failed row, or a case with no attorneys, still gives exactly one output row.
- Cell values: `None` becomes `""`, booleans become `TRUE`/`FALSE`, lists and dicts become JSON text, numbers stay numbers.

Headers are auto-mapped, like the n8n version. Nobody writes headers by hand. `write_rows` reads the output tab's existing header row, collects every key from every dict, and `merge_header` adds any new keys to the end. Existing columns never move. Each row is built in header order, with `""` for any header a dict does not have. Header goes to row 1 with `update`, data rows go below with `append`, so nothing is ever overwritten.

## Prompts

- Placeholders are `{{name}}` (no spaces, no `$json`). The n8n `{{ $json.x }}` syntax was converted on 2026-10-08.
- `fill_template` errors on a missing or an unused value (catches typos in either direction), and fills in one regex pass so `{{...}}` text inside the PDF is never replaced.
- Expert prompt: `prompts/experts/ariel_cohen_emergency_medicine.txt` (Dr. Ariel Cohen, emergency medicine and pediatric emergency medicine). Naming rule from the user: expert name first, specialty as the suffix, snake_case. Placeholders: `{{pdf_text}}`, `{{opener_number}}`.
- Second expert prompt (added by the user 2026-10-10): `prompts/experts/dr_phil_beron_product_liability.txt` (Dr. Phil Beron, radiation oncologist, product liability cancer causation). Extra field `primary_causation_issue` (lands as an extra column after the defaults). As first added it would have failed every row (`{{ $json.pdf_text }}`, no `{{opener_number}}`, no `Return EXACTLY this JSON structure:` line, one-liner null on `not_fit`) and left case name, fit_reason, confidence, claim amount and firm without rules. Fixed 2026-10-10 with the user's approval by giving it the Ariel prompt's structure and shared sections (attorney normalization, firm, case name, claim amount, `not_fit` neutral one-liner, two openers, replacement rules), keeping the oncology wording. Prompt version `7836935cd4b3`. Filename starts `dr_` unlike `ariel_cohen_...`; left as the user named it (renaming later orphans its cache entries). Not yet run on a real sheet.
- Third expert prompt (added by the user 2026-10-10): `prompts/experts/dr_phil_beron_med_mal.txt` (same expert, oncology medical malpractice: delayed diagnosis, loss of chance, radiation errors). Detailed and well specified as written. Extra columns: `cancer_type`, `cancer_stage`, `alleged_cancer_errors` (a list, written as JSON text), `causation_issue`. `plaintiff_firm` lists ALL plaintiff firms joined by `;` (unlike the other prompts; helps `email_check` with co-counsel). `cancer_type`/`cancer_stage` use "Cancer type not specified." / "Stage not specified." instead of null, by design. Fixed 2026-10-10 with the user's choices: placeholder syntax, `Return EXACTLY this JSON structure:` line, two openers via `{{opener_number}}`, neutral `not_fit` one-liner (the original said both "never null" and "null on not_fit"), `case_name_short_oncology_medmal` renamed to `case_name_short` with the shared "Party A v Party B" Title Case format, confidence bands converted from 1 to 10 to 0 to 100 (x10). Rule for all expert prompts (user decision): shared columns (`case_name_short`, `confidence_score` 0 to 100, one-liner on every row) keep one name and one scale across experts. Prompt version `4701c75578bc`. Not yet run on a real sheet.
- The opener replaces n8n's `random_template`: 1 on odd rows, 2 on even rows (`pick_opener`), so reruns give the same sentence.
- Email lookup: the n8n request body was split into `email_lookup_system.txt` and `email_lookup_user.txt`, wording kept. The `model` field was dropped (it lives in config). With the user's approval, the user message gained `Law firm: {{firm}}.` (filled from `plaintiff_firm`), since it tells Perplexity to visit the firm website but never named the firm. Placeholders: `{{first_name}}`, `{{last_name}}`, `{{firm}}`, `{{address}}`, `{{phone}}`. Missing values are sent as `unknown`.
- `test_format_output` reads the JSON schema straight out of every file in `prompts/experts/` and checks each field reaches an output column. A new expert prompt must keep the line `Return EXACTLY this JSON structure:` followed by the JSON. This test was checked by deliberately removing `attorney_phone` from the mapping: it failed and named the field.
- `TestEveryExpertPromptFitsThePipeline` (in `test_format_output.py`, added 2026-10-11, test first) checks every expert prompt: fills with only `pdf_text` + `opener_number` and leaves no `{{`, has no n8n `$json`, schema has an `attorneys` list with the five attorney keys, has `case_name_short` and `outreach_one_liner`, no `case_name_short_*` variant, no bare `confidence`; schema has `expert_fit`, `fit_reason`, `confidence_score` and the text names `strong_fit`, `possible_fit`, `not_fit` (the lookup scale); no drafting leftovers (`SAME AS ORIGINAL`, `contentReference`/`oaicite`, markdown links, pasted chat openers); templates never hard-code `"I came across [CASE_NAME]` outside the opener list (exempt: prompts that pair one template per opener with `If template 1`, and Sedlik, which says the opener is not used); at most one `OUTREACH ONE-LINER RULES` header; every prompt contains `Party A v Party B`; no two expert prompts share 90% or more of their lines (MEDILEX and the old Ron Berman were 100%). Every check was seen failing for the right reason before the prompts were fixed.

28 expert prompts imported from n8n (2026-10-11, user request, read only via the `n8n` MCP server). Format changes only, the wording is the user's and was not edited. Conversion rules applied: `{{ $json.pdf_text }}` -> `{{pdf_text}}`, `{{ $json.random_template }}` -> `{{opener_number}}`; prompts with no opener got the standard two-opener list; prompts where the model picked one of several fixed templates got `You MUST use TEMPLATE {{opener_number}} below` (so a third template is never used: Steve White, Sam Morhaim); `RETURN STRUCTURE` / `# RETURN EXACTLY THIS JSON STRUCTURE` -> `Return EXACTLY this JSON structure:`; shared columns: `case_name_short_police` / `_maxwell` / `_surg_onc` -> `case_name_short`, Morhaim `confidence` -> `confidence_score`, 1 to 10 confidence bands x10 (Dardashti, Prison Medicine), every "one-liner is null on not_fit" rule replaced by the standard REQUIRED line plus the neutral not_fit sentence (also in final-validation lines). Prison Medicine: `plaintiff_attorneys` -> `attorneys`, and it had no one-liner at all, so the standard opener + REQUIRED + fit/unclear/not_fit block was added; that block is the only new wording and needs the user's approval. Sedlik picks its template by rule, so it got a line saying `{{opener_number}}` is not used. All converted by a scratch script (`convert.py`, session scratchpad, not in the repo) where every replacement asserts its count.

Source workflow (id) and current prompt version (after the 2026-10-11 wording fixes): al_vangura_motor_vehicle (Vk90lfvLCac9QqOl, ea40c80b14d7), al_vangura_product_liability (p8Gq9qKx9L5tu8lA, cad0f077d792), amanda_sedlik_ehr_nurse_consultant (EAZkBKGI4moCllQc, 1461baadad2a), anthony_andre_slip_and_fall (ohSqoDq9AHzIQdsw, 94cced785f04), artur_sadowski_police_procedures (HalgM0MT46JWBCBA, ba70be0d3af8), crista_lopes_ai_software_ip (52zWBalhwhf1L6Wo, 1453597a3418), darrin_mangiacarne_addiction_medicine (rIoreqfH9V7HYZIv, 5ff0bb90730c), david_smith_product_liability (svB94kIJPcir2dGY, 4f9c660b1669), gary_white_retail (MQyqpp1HM88nO5G4, c2cf74765877), george_miller_surgical_oncology (bp0ioBemt89xkfjL, 543349e41d88), jeffrey_grusenmeyer_forensic_architect (iQKYPNKA4QJMZ8gR, f1943e080da7), katie_maxwell_family_medicine (WC7UpaHd4S2AsXHQ, cc8deeca5827), kevin_meier_neurointensivist (hEbOvClOLvI1usnX, fa6fd607f712), kit_darby_aviation (Esz5XL8NRqNDJCAw, 9314ee128691), laura_van_de_laar_ent (QMyougCqDg3PVOS5, cb6694d9acc2), medilex_medical (b67ROdlZNcm9Qf9W, abf1e324f35b), phil_simmons_real_estate (edZPMo6Qko3A9dCX, c785dde5452b), prison_medicine (vQ9ml26HxPCJ1V2r, c6418c1cb9b4), raphael_sadiwa_life_care_planner (quk8B15rZ7nkZrYZ, 67005049fe7f), raphael_sadiwa_physical_therapy (FMvsRiIhboN7Qa93, 1b893f629f1b), rob_wallace_trademark (kp20HyxIO2SxRUpj, ffa3dfe7172c), ron_berman_dog_behavior (written new, see below, 3b39d18f4782), sam_morhaim_periodontics (Gg2Cn9bOEZnJsp8r, e38539358421), sandra_clark_andrew_zimbaldi_property_management (jsycoM1OH7YvfUQn, c783a2fa0c66), simon_dardashti_pain_management (tMyLy5Y76WUKW0X2, c2ba73d8fa90; an OpenAI/gpt-5-mini workflow, runs on DeepSeek here, user chose to leave that as is), steve_white_forensic_pathology (VsNVoM9LGXkckgMF, 3a2b73588b4b), veronica_carullo_pediatric_anesthesiology (zRMQczQwMD7K4Cj1, 976559eac6b8), wayne_evans_gymnastics (gyhvOuwYmaEbyxAm, 9ff6d4846f55). `dr_phil_beron_med_mal` also changed (opener fix) and is now 0ff18707327f. None has been run yet, so no cache entry is affected.

Several of these are OLDER copies, because the newest workflow for that expert still had MCP access off: Anthony Andre, Crista Lopes, Laura van de Laar, Darrin Mangiacarne, Steve White, Amanda Sedlik, Al Vangura MVA, David Smith, MEDILEX, Property Management (user said older DeepSeek copies are fine). The newer copies may have newer wording: hfmhNxwTpf4aFFvq, wyPwJqK23kZSuBKC, wYNcXn1kcsLrG6B1, JLtlvzD36f1mDtIC, Jnruo9ikAYib5EwH, j9Et6FMOKR6amNs8, JDXKVJ9I6qqPHOLH, TsFAORAOWJ9YyzoN, XWofmRnXIqCAd8ox, ua1b7bwVA2b560c1.

Not imported: Cassandre Voltaire (LeSrtemyPy0qTdPo): the prompt screens `{{ JSON.stringify($json) }}` (row data, not the PDF) and returns no attorneys, case name, summary or one-liner, so it cannot run in this pipeline without new wording. No readable copy at all: Sameer Somal, Paul Johnson, Bob Kingsbery, Bob Stolzberg, Keith Chamberlin, Carl Berkowitz (MCP access still off on every copy).

Wording fixes (2026-10-11, user approved all nine listed problems; the tenth, Dardashti being an OpenAI prompt, was skipped by the user). Done by a scratch `fix.py` with counted replacements: (1) pasted chat openers removed (Artur, Mangiacarne). (2) `(SAME AS ORIGINAL)` sections (Artur, Gary White, Property Management, both Sadiwa) and the prompts with no attorney/firm/case-name rules at all (Al Vangura x2, David Smith, Rob Wallace) got the shared attorney, firm and case-name sections copied from the Ariel prompt (lines 35 to 151). (3) Ron Berman: every n8n copy (XT0SLWjMN6Ywa8q7, DmRsKemK8VBjBM0l, dM_G5q0CE_v8kJNR9aToA, LnOg8AXeVNKTPFEwE1JL7, Brpbw6qALbPclK5Z) was the generic MEDILEX prompt, so a new dog-behavior prompt was written (scratch `ron_berman.py`): Ariel's shared sections, dog-specific nature_of_suit, fit rules, primary_issue and one-liners; it describes him only as "a dog behavior expert", no credentials invented. The user should check its fit rules. (4) Lookup scale: Sedlik's own scale renamed `fit_level` and mapped to `expert_fit` (high→strong_fit, medium and low→possible_fit, not_applicable→not_fit; low maps to possible_fit because the prompt still pitches low-fit cases as a future resource); Prison Medicine fit/unclear → strong_fit/possible_fit; Morhaim `expert_fit` follows `morhaim_status` (qualified→strong, requires_manual_review→possible, not_qualified→not_fit) and `qualification_reason` became `fit_reason`; Kit Darby, Andre, MEDILEX, Steve White got an EXPERT FIT section, `fit_reason`, and a neutral not_fit one-liner. (5) `confidence_score` 0 to 100 added wherever missing. (6) Rob Wallace citation junk removed (and a missing period), Dardashti markdown links reduced to their text and stray `# ` markdown artifacts removed. (7) Crista Lopes: the first, shorter one-liner section was deleted, a PRIMARY TECHNICAL ISSUE value list added, plus a new `llm_training_data` value and one-liner. (8) George Miller, Prison Medicine and Dardashti now use the shared "Party A v Party B" case-name rules; Sedlik `expert_fit_reason` → `fit_reason`. (9) Templates that hard-coded "I came across [CASE_NAME]" now start with `[OPENER]`, with a note under the opener list (Phil Simmons, Wayne Evans, Grusenmeyer, Mangiacarne, and the same pattern in Katie Maxwell, Laura van de Laar, Dardashti, `dr_phil_beron_med_mal`); Steve White and MEDILEX neutral sentences say which opener to use. All new wording (fit criteria for Kit Darby, Andre, MEDILEX, Steve White, the Sedlik and Morhaim mappings, Crista's value list, the whole Ron Berman prompt) is the agent's and needs the user's read before a paid run.

## Modules as built

### sheets.py

- `get_service()` builds the Sheets client. `main.py` calls it once.
- `get_service_account_email()` reads `client_email` from the service account JSON, for the "share it with" hint.
- `quote_tab(tab)` pure. `'Tab'` with inner `'` doubled. Every A1 range goes through it, because tabs now come from any linked sheet and names with spaces or digits break unquoted ranges.
- `get_tabs(service, sheet_id)` returns `([{"title", "sheetId"}, ...], None)` in sheet order, or `(None, error)`. This is the first call of a run, so it doubles as the access check.
- `get_sheet_values(service, sheet_id, range_name)` returns `(values, None)` or `(None, error)`. Catches `GOOGLE_ERRORS = (HttpError, TransportError, OSError)` only. A missing tab comes back as `Unable to parse range`.
- `ensure_tab(service, sheet_id, tab)` uses `get_tabs`, returns `(True, None)` if it created the tab, `(False, None)` if it existed. Appending to a missing tab fails, so the pipeline calls this once before any paid call.
- `rows_to_dicts(values)` pure. Returns `(rows, None)`, or `(None, "no header row")` if row 1 is missing or blank. Pads short rows with `""`, adds `row_index` (starts at 2), keeps blank rows.
- `chunk_rows(rows, size)` pure. Splits rows into batches of `SHEETS_BATCH_SIZE`.
- `merge_header(existing, new_keys)` pure. Copies `existing`, appends unseen keys at the end, drops duplicates.
- `dicts_to_rows(dicts, header_row)` pure. One list per dict in header order, `""` for missing keys, keys not in the header are dropped, no header row in the output.
- `write_rows(service, sheet_id, tab, dicts)` reads only row 1, merges headers, writes row 1 with `update`, appends data rows in batches of 500 with `insertDataOption="INSERT_ROWS"`. Logs a warning for each new column only when the tab already had a header (that signals LLM key drift; on a brand new tab every column is new and the warnings were pure noise). Returns `(rows_written, None)` or `(None, error)`; a failed batch reports how many rows already landed.

### sheet_link.py

- `parse_sheet_link(link)` pure. Returns `({"sheet_id", "gid"}, None)` or `(None, error)`. `gid` is `None` when the link has no tab.
- `pick_input_tab(tabs, gid, input_tab)` pure. The priority rule above. Errors name the unknown tab or gid and list the real tabs.

### pdf_text.py

The pipeline only ever calls `get_pdf_text(client, url)`. Everything else is internal.

- `get_mistral_client()` builds the Mistral client. `main.py` calls it once.
- `download_pdf(url)` uses `requests` with `DOWNLOAD_TIMEOUT`, `raise_for_status()`, returns `(bytes, None)` or `(None, error)`. Bytes stay in memory, never written to disk.
- `strip_wrapper(pdf_bytes)` pure. `.find(b"%PDF-")`, `-1` means no PDF (formsite links land here), otherwise slice from there.
- `extract_native_text(pdf_bytes)` uses `pypdf` through `io.BytesIO`. Returns `(text, page_count, None)` or `(None, 0, error)`.
- `needs_ocr(text, page_count)` pure. True if the text is empty, pages < 1, or **visible (non-whitespace) chars per page** < `MIN_CHARS_PER_PAGE`. Per page, never a flat total: a 1 page 250 char letter is real, a 40 page scan with 320 chars of stamps is not.
- `ocr_pdf(client, pdf_bytes)` returns `(text, pages billed, error)`. Pages come from `usage_info.pages_processed`, falling back to `len(response.pages)`. Sends the cleaned bytes as a base64 data URL, never the original URL (Mistral would redownload the unstripped file and you still pay). Joins `page.markdown` with `"\n"`, then `html.unescape`. One attempt, no retry.
- `cap_text(text, max_chars)` pure. At or under the limit comes back unchanged. Over it keeps the first 70 percent and last 30 percent of `max_chars`, so the attorney signature block at the end survives.
- `get_pdf_text(client, url)` download, strip, native, OCR only if `needs_ocr`, cap once at the end. Adds `cost`.
- If `pypdf` cannot open a PDF, return a `native:` error. Do not fall back to OCR on a probably broken file.
- `pdf_text.py` owns how OCR is done. Since 2026-10-09 the pipeline (`get_text`) keeps the OCR text it returns, in `.cache/ocr/`, and reuses it instead of calling `get_pdf_text` again. See Prompt versions and the OCR text store.

Measured on `Final` (2026-10-08), visible chars per page: real complaints 1,360 to 1,950; row 6 (NJ e-filed scan, only a court stamp per page) 64; row 10 (scan, no text layer) 0. Pleading paper line numbers 1 to 28 alone are about 47 per page. The 100 threshold sits safely between.

### llm.py

- `get_openrouter_client()` builds an `openai.OpenAI` client with `base_url=OPENROUTER_BASE_URL`, `timeout=LLM_TIMEOUT`, `max_retries=LLM_MAX_RETRIES`.
- `reply_cost(usage)` pure. `usage.cost` as a float, 0.0 if missing or null.
- `chat(client, model, messages, json_mode)` returns `(reply text, cost, None)` or `(None, cost, error)`. Catches `openai.APIError`. Treats an empty `choices` list (OpenRouter can answer 200 when the upstream provider failed) and an empty reply as errors.
- `parse_json_response(content)` pure. Strips code fences, rejects a top level list, finds the first `{`, decodes with `raw_decode` so text after the object is ignored.

### prompt_template.py

- `load_prompt(path)` returns `(text, None)` or `(None, error)`.
- `fill_template(template, values)` pure, see Prompts.

### extract.py

- `pick_opener(row_index)` pure: 1 for odd, 2 for even.
- `build_extract_prompt(template, text, row_index)` pure.
- `clean_attorneys(attorneys)` pure. Drops entries with no name and no email (the prompt's empty template object comes back sometimes), lowercases and trims emails, keeps one attorney per email address. Attorneys without an email are all kept.
- `one_liner_warning(one_liner)` pure. Returns the warning text or `None`.
- `validate_extract(data)` pure. Error only if `attorneys` is not a list of objects (the data is unusable). A blank, null or `[CASE_NAME]` one-liner sets `extract_warning` and keeps the data (changed 2026-10-08, user decision: never throw away a paid extraction for a bad one-liner; ER sheet row 4 was lost this way). Returns a new dict, never modifies the input.
- `extract_case(client, template, text, row_index)` prompt, chat, parse, validate. Returns `(extract, cost, error)`. Errors are prefixed `prompt:`, `llm:`, `parse:`, `validate:`.

### email_lookup.py

- `needs_lookup(attorney, expert_fit)` pure. Only named attorneys (first or last name) with no email, on `EMAIL_LOOKUP_FITS` cases (user decision: not fit cases are never pitched, so never paid for).
- `build_lookup_messages(system, user_template, attorney, firm)` pure.
- `parse_lookup_email(content)` pure. Reads `{"emails": [...]}`, returns the first valid address lowercased with any `mailto:` prefix removed, `""` if none is valid, an error if the reply has no `emails` list or no JSON.
- `merge_email(attorney, email)` pure. Copies every field, overwrites only `email`.
- `email_check(email, firm)` pure. See the row dict section.
- `lookup_email(client, messages)` one Perplexity call, returns `(email, cost, error)`.
- `fill_missing_emails(client, system, user_template, extract, lookup_enabled)` adds `needs_email_search`, `search_query`, `email_source`, `email_check` to every attorney, runs lookups, returns `(new extract, cost, [errors])`.

### format_output.py

- `build_output_rows(expert, input_row, link_column, pdf_result, extract, extract_error)` pure. See The row dict.
- `format_value(value)`, `pdf_was_downloaded(pdf_result)` pure helpers.

### cache.py

- Key is `sha256(expert + "\n" + url.strip())`, one JSON file per key in `.cache/`. Same document for two experts is two entries (CLAUDE.md originally said URL keyed; expert was added because the sheet is shared across experts).
- Stores `{url, expert, source, cost, email_lookup, extract}` after email lookup (`email_lookup` added 2026-10-08 with the switch) (`cost` added 2026-10-08, older entries lack it and lack `email_source`/`email_check`/`extract_warning`; they still build rows, those columns are just blank). A hit skips download, OCR, LLM and lookup.
- Not cached: PDF failures (free to retry), extract failures, and rows where any email lookup failed (so the next run retries the lookup; this costs one more extract, about $0.005 to $0.02).
- `load_cached` returns `(None, None)` on a miss, `(None, error)` for an unreadable file (the pipeline then processes the row again).
- Written atomically through a `.tmp` file and `os.replace`.
- Matching is on expert + exact PDF URL only. No sheet cell (case name, number, anything else) is compared. Checked 2026-10-09: all 1,036 entries have distinct URLs, so no URL was paid twice. But the same complaint under different URLs is paid each time: 14 entries are one mass filing (108 pages each, text identical except the case number in each page header, `3:23-cv-02856` vs `02857`), about $0.016 each, $0.23 in total. Others: one case x3, several x2 (case names in the private notes). A text hash key would not catch these either (the header differs). Not changed, user not yet asked.
- `text_key(url)` is `sha256("text\n" + url.strip())`, the key of the OCR text store (`OCR_CACHE_DIR`). It never collides with `cache_key`. `load_cached`/`save_cached`/`touch_cached` are generic JSON helpers taking a folder, so the OCR store uses them too.
- Every entry stores `prompt_version` (since 2026-10-09). See Prompt versions and the OCR text store.
- `touch_cached(cache_dir, key)` sets the entry's file time to now. `process_row` calls it on every cache hit (a failure only logs a warning), so a file's mtime means "last written or used". The prune relies on this. Entries carry no timestamp field; mtime is the only age, so copying `.cache/` without `cp -p` resets every age.
- Size (measured 2026-10-09): 1,036 entries, 4.3 MB on disk (`du`; `cache_tool.py stats` reports 2.8 MB because it sums file sizes, not disk blocks), files 642 B to 6.9 KB, average 2.7 KB. Only the finished extract is stored, never PDF bytes or text, so a million complaints would be about 3 GB. Size based (FIFO or at a GB limit) deletion was discussed 2026-10-09 and not built: 20 GB would be about 7.4 million entries, and deleting 2 GB of them would throw away about $5,900 of paid extraction. At that scale the real problem would be millions of files in one folder (fix: a different store such as SQLite), not disk space. Age based pruning was built instead (see cache_maintenance.py), for data retention. Deleting `.cache/` (or one entry) is safe, it only means those documents are paid for again on the next run. The folder holds client case data, so delete it when the client work ends.

### Prompt versions and the OCR text store

Built 2026-10-09, user request and approval. Problem: the cache matched on expert + URL only, so editing a prompt in place silently served old answers, and saving it under a new name re-paid everything including OCR. A new output column requested by the client is the same case, since the field comes from the prompt.

The rule, in the user's words "the redo will redo the whole thing, and that is exactly what we want": a prompt change means the LLM step is redone for every affected complaint, but only when someone chooses it, and OCR is never paid twice.

- `prompt_template.prompt_version(template)` pure: first 12 hex chars of `sha256` of the prompt with all whitespace collapsed. Any changed word gives a new version; spacing and line breaks do not. Only the expert prompt is fingerprinted, not the lookup prompts and not `EXTRACT_MODEL` (changing the model does NOT mark entries as changed).
- `load_prompts` adds `prompts["expert_version"]`. Every new cache entry stores it as `prompt_version`.
- `run_plan.row_status(cached, current_version, lookup_enabled)`: `new` (no entry), `prompt changed` (version differs OR is missing; an unstamped entry cannot be trusted), `lookup owed`, `cached`. `prompt changed` wins over `lookup owed`.
- Control (user asked "how are we going to control it?"): the run refuses to start if any selected row is `prompt changed`, unless `--redo-changed` (re-extract them, paid) or `--keep-old` (use the old answers, free; the entry keeps its old version, so it is still `prompt changed` next time). The two flags are mutually exclusive. The error is prefixed `prompt:`. It comes before `ensure_tab`, so nothing is created or paid.
- `--dry-run`: logs the plan (`plan for prompt <v>: N rows, a cached (free), b prompt changed, c new, d lookup owed. Estimated cost about $X`), warns if a real run would stop, returns `{"dry_run": True, <counts>, "estimated_cost_usd"}`. Reads the sheet and the cache only, creates no tab. Replaces the old `--start-row` past the end trick.
- Estimate: `(new + prompt changed) * ESTIMATED_COST_PER_ROW` ($0.012, the higher of the two measured run averages, $0.008 and $0.0117), prompt changed rows left out under `--keep-old`, owed lookups left out. Deliberately rough; it overstates a redo that reuses OCR.
- `--max-cost N`: after each row, if the run's logged cost reaches N and rows remain, pending rows are written, the log says `Continue with --start-row <next>`, the summary has `stopped_early: True`. A single row can go past the cap (it is checked after the row).
- OCR text store: `pipeline.get_text` looks in `.cache/ocr/<text_key(url)>.json` first (`{url, cost, text}`, text already capped). On a hit no download and no OCR (`OCR text reused, no OCR paid`). After a fresh OCR the text is saved before the extract call, so a failed extract no longer re-pays OCR either. Keyed by URL only, so any expert and any prompt version reuses it. Native text is not stored (downloading again is free). The 150 OCR entries cached before 2026-10-09 have no stored text; their first redo pays OCR once (about $0.20 in total).
- Stamping (2026-10-09, one time, scratch script, not in the repo): all 1,036 existing entries got `prompt_version` `9f3bd9581a55` with their file times kept. Safe because the prompt file was last saved 2026-10-08 02:15 +0600 and the oldest entry is 02:22 +0600, so every entry was made with today's prompt. A copy of `.cache/` from before stamping is in the session scratchpad (temporary).
- Checked 2026-10-09: 176 unit tests; a stubbed `process_row` flow in a scratch cache (new row: 1 OCR + 1 LLM call; repeat: 0; edited prompt with keep: 0; with redo: 1 LLM call, 0 OCR, entry version updated; repeat on the edited prompt: 0); a stubbed `run_pipeline` (dry run created no tab and processed nothing; `--max-cost 0.10` at $0.03 a row stopped after 4 rows, wrote them, said `--start-row 6`); the real cache against a scratch prompt copy with one word changed (1,036 older) and with only trailing spaces added (1,036 current). NOT yet checked: a real `--dry-run` against a real sheet (blocked by the tool permission check in the build session; the user ran it at 21:50, see Status), and a real paid redo.

### cache_maintenance.py and cache_tool.py

Built 2026-10-09, user request (the user picked both: stats and the 90 day prune).

- `scan_cache(cache_dir)` returns `([{path, bytes, modified, entry}], None)` or `(None, "scan: ...")`, walking subfolders too (the OCR store). `entry` is the parsed JSON, `None` for an unreadable `.json` (logged as a warning) or a `.tmp`. A missing folder is an empty cache.
- `current_prompt_versions(experts_dir)` returns `({expert: version}, None)` for every `.txt` in `prompts/experts/`.
- `select_older_than(files, now, max_age_days)` pure. Strictly older than the cutoff; exactly at the limit is kept. Any kind of file (unreadable, `.tmp`) is selected by the same rule.
- `summarize_cache(files, now, max_age_days)` pure. `entries`, `unreadable`, `stray_tmp`, `bytes`, `oldest`/`newest` (UTC dates of mtime), `by_expert`, `by_source`, `by_fit` (missing values count as `unknown`), `by_prompt` (`{expert: {"current", "older"}}`, an entry without a version counts as older), `ocr_texts`/`ocr_bytes` (OCR store files, not counted as entries), `cost_usd`, `entries_without_cost`, and `prunable_files`/`prunable_bytes`/`prunable_cost_usd` (what a prune would remove and cost to redo; OCR texts add no cost there, their OCR cost is already inside their entry's cost). Prune deletes OCR texts by the same age rule; reuse touches them.
- `delete_files(files)` returns `(deleted, None)` or `(None, "prune: deleted N of M, then ...")`. An already missing file is skipped.
- `cache_tool.py stats [--older-than-days N]` and `cache_tool.py prune [--older-than-days N] [--yes]`. Without `--yes` prune is a dry run. N must be at least 1. Default N is `CACHE_MAX_AGE_DAYS = 90`. Manual only, never run automatically by the pipeline (it deletes paid work, so a person decides when). Output goes through `logging`, like main.py.
- Checked 2026-10-09: 10 unit tests; `stats` and dry run `prune` on the real cache (deleted nothing); a real `prune --yes` on a scratch copy with 5 entries backdated 120 days plus a broken file backdated 100 days deleted exactly those 6; `touch_cached` on a real file and on a missing one.
- First real stats (2026-10-09): 1,036 entries, all `ariel_cohen_emergency_medicine`, 886 native, 150 OCR, 942 `not_fit`, 47 `strong_fit`, 45 `possible_fit`, 2 `unknown`. $9.1946 stored cost, plus 296 entries from before cost logging. Oldest 2026-10-07. Dates in `stats` are UTC (the machine is +0600, so that is 2026-10-08 local).

### pipeline.py

- `should_process(row, link_column)`, `select_rows(rows, link_column, start_row, limit)`, `row_failed(output_rows)`, `row_warned(output_rows)` pure. `--limit` counts only rows that will actually be processed.
- `load_prompts(expert)` loads the expert prompt and both lookup prompts. An unknown expert stops the run before anything else.
- `lookup_still_owed` moved to `run_plan.py` (2026-10-09), unchanged.
- `lookup_and_cache(openrouter, prompts, row_index, key, entry, lookup_enabled)` runs `fill_missing_emails` on `entry["extract"]`, caches the entry (adds lookup cost, sets `email_lookup`) unless a lookup failed. Used for fresh rows and for owed lookups on cache hits.
- `get_text(mistral, row_index, url)` the OCR text store in front of `get_pdf_text`.
- `use_cached(openrouter, prompts, expert, row, key, cached, lookup_enabled)` builds rows from a cache entry: runs an owed lookup, otherwise touches the entry. Logs `cache hit, no paid calls` or `cache hit from prompt <v>, kept (--keep-old)`.
- `process_row(..., lookup_enabled, redo_changed)` never raises, returns `(output_rows, cost)`. A cache hit goes to `use_cached` unless the row is `prompt changed` and `redo_changed` is set; then `get_text`, `extract_case`, `lookup_and_cache` (a redo also redoes the email lookup), `build_output_rows`. Logs every failure and warning with its `row_index`, and the row's cost.
- `plan_rows(selected, expert, current_version, lookup_enabled)` reads the cache for each row and returns the statuses. Free.
- `open_sheet(service, link, input_tab)` parse the link, `get_tabs`, pick the input tab. Returns `({"sheet_id", "input_tab"}, None)`.
- `run_pipeline(service, mistral, openrouter, link, expert, input_tab, output_tab, start_row, limit, lookup_enabled, prompt_change, dry_run, max_cost)` load prompts, `open_sheet`, refuse input tab == output tab, read the input tab (fails loudly on no header row or a missing link column), select rows, log the plan, stop on a prompt change (`prompt_change` is `stop`/`redo`/`keep`), return early on a dry run, `ensure_tab` for the output tab, then loop. Writes every `WRITE_EVERY_ROWS` input rows, at the end, and when `max_cost` stops the run, so a crash loses at most that many (and they are cached). Returns `({"processed", "failed", "warnings", "rows_written", "cost_usd", "stopped_early"}, None)` or `(None, error)`.

### main.py

- Options added 2026-10-09: `--dry-run`, `--max-cost`, and the mutually exclusive `--redo-changed` / `--keep-old`. `prompt_change_mode(args)` turns them into `redo`/`keep`/`stop`.

- Sets `logging.basicConfig`, quiets library loggers: `pypdf` to ERROR (dozens of `fontTools` font warnings per run), `httpx2` to WARNING (one line per HTTP request, from both the OpenAI v3 and Mistral SDKs; the logger is `httpx2`, not `httpx`), `googleapiclient.discovery_cache` to ERROR. Raise them back to INFO when debugging a library.

## Running

```
uv run python main.py --link "https://docs.google.com/spreadsheets/d/<id>/edit?gid=<tab>" --expert ariel_cohen_emergency_medicine --limit 10
uv run python main.py --link "<link>" --expert ariel_cohen_emergency_medicine --start-row 12
```

Quote the link: `&` and `#` in it mean something to the shell. `--link` (required), `--expert` (required), `--input-tab` (overrides the link's tab), `--output-tab` (default `Output`, created if missing), `--start-row` (default 2), `--limit` (default all), `--no-email-lookup` (skip the paid Perplexity lookup, default is lookup on), `--dry-run`, `--max-cost`, `--redo-changed`, `--keep-old` (see Prompt versions and the OCR text store).

Routine for a prompt change or a new column (also in README.md): edit the prompt, `--dry-run`, then `--redo-changed --limit 20 --output-tab "Output v2"`, check the sheet, then the rest with `--start-row`. A new tab keeps old and new answers apart, because output is appended, never deduplicated.

`--no-email-lookup` (built 2026-10-08, user request): no Perplexity call is made, but every attorney is still marked (`needs_email_search`, `email_source`), so the output columns do not change. The run log says `email lookup on` or `email lookup off`. Rows cached during an off run are marked `"email_lookup": false` in the cache; the next run with lookup on pays only for their lookup (no download, OCR or extract) and updates the entry.

A free way to check a link without processing anything: `--dry-run`. It logs `sheet <id>, input tab '<tab>', output tab '<tab>'` and the plan, and creates no tab. (`--start-row` past the last data row still works, but it creates the output tab if missing.) Output rows are appended, never deduplicated, so use `--start-row` to continue after a partial run instead of repeating rows.

## Lessons from this rewrite

- `mistralai` v2 moved the import: `from mistralai.client import Mistral`. OCR is `client.ocr.process(model=..., document={"type": "document_url", "document_url": ...})`, text is in `response.pages[i].markdown`.
- `openai` is v3 (3.26.0). `OpenAI(api_key, base_url, timeout, max_retries)` and `client.chat.completions.create(model, messages, response_format)` still work as before. Its HTTP logger is `httpx2`.
- Libraries change. Check the installed version (`uv pip show <pkg>`) and inspect the real signatures before relying on memory.
- A broad `except Exception` turns code bugs (a missing import, a wrong attribute) into quiet "failed" rows. After any change to a function with one, run it on a real file. On paid calls this costs money: the call already happened before the bug.
- `text.strip()` only trims the ends. To measure how much real text there is, count non-whitespace characters (`len("".join(text.split()))`). This is what let row 6 skip OCR.
- A wrong result that looks like a success gets cached. After fixing a bug that produced bad rows, delete those rows' `.cache/` entries (key from `cache_key(expert, url)`) and the bad rows in `Output` before rerunning.
- Law firm sites often hide emails behind Cloudflare email protection. Perplexity then returns `mailto:[email protected]` (with a non-breaking space) instead of the address. `parse_lookup_email` treats it as not found. Real case (attorney and firm in the private notes): the true address was on the firm site, the lookup returned the protected placeholder.
- Perplexity replies can carry a `mailto:` prefix. It is stripped before validating.
- `plaintiff_firm` is only the FIRST firm listed. Co-counsel from a second firm get flagged `domain does not match firm` even when right. Seen on a real ER case where lookups found addresses at a co-counsel firm's domain, and some firms use unrelated domains. That is why `email_check` flags and never rejects.
- Complaints sometimes list a shared staff inbox under one attorney (seen on a real complaint). The pipeline writes what the document says.
- Numbers written here (test counts, row counts, costs) are copied from real output, never worked out in your head. The test count was misstated twice on 2026-10-08 that way.
- Read the last line of a traceback first. The traceback also prints the exact line it ran, compare it to what you think is in the file.
- Code at the top level of a module runs on import, including during tests. Outside world calls only ever happen inside a function.
- n8n MCP (2026-10-11): `get_workflow_details` only works on workflows with `availableInMCP: true` (workflow Settings, "Available in MCP", or the bulk action in the list, which the user used). Confirm with `search_workflows` before reading; the user enabled the wrong copies twice because names are near duplicates, so give workflow ids, not names. A detail result is 50 to 130k chars: the harness either inlines it or saves it under `tool-results/`, and inlined ones are only in the session log (`~/.claude/projects/<project>/<session>.jsonl`). A scratch `collect.py` read both into one JSON per workflow, so no prompt was retyped by hand. The extraction prompt is the `chainLlm` node's `parameters.text` (or the `openAi` node's `responses.values[0].content`), with a leading `=` to strip.
- Run time misquoted (2026-11-09). **What went wrong:** the agent told the user "248 complaints in about 20 minutes" today, from memory; the only timed run is the third run, 81 new complaints in 22 minutes (about 15 seconds each, so 248 would be about an hour). **The fix:** corrected in the reply and the client deck uses the real figure. **Why it matters:** speed is now a client selling point; quote only timed runs from this file, same rule as costs and test counts.

- The email lookup on/off switch was checked with a temporary cache folder: off run (1 extract call, cached `email_lookup: false`), then on run (1 lookup call only, cost added to the entry), then on again (no calls).
- Junior added an unasked column (2026-11-22, task 001). **What went wrong:** the junior's `schema.sql` gave `extracts` an extra `text` column that the task did not list and its report did not mention; all its tests passed because none checked the column list. **The fix:** sent back with a test-first fix (`test_extracts_has_exactly_the_planned_columns`), and the rule that any deviation from the task gets a line in the report. **Why it matters:** a green test run does not prove the junior did only what was asked; the senior reads the diff against the task, not just the report, and tasks should name a test for every shape that matters.

- Test run hung on a missing test database (2026-11-22, senior). **What went wrong:** while reviewing 005 the senior ran its suite with `TEST_DATABASE_URL` pointing at `enrichment_test_005`, which did not exist; every database test waited on the pool (about 30 s each) and the command hit the 2 minute timeout. **The fix:** stopped it and reran without `TEST_DATABASE_URL` (005 needs no database): 231 OK, 27 skipped. **Why it matters:** only set `TEST_DATABASE_URL` to a database that exists (`enrichment_test`, or the task's `enrichment_test_NNN` once created); a wrong one does not fail fast, it hangs.

- Wrong source of truth for "production prompt" (2026-11-22, senior). **What went wrong:** the senior built `prompts/expert_map.csv` from the client's job-board index of workflows and called 8 experts' prompts "matching production"; n8n's execution history then showed the team runs different, newer "[Sub-workflow]"/"(Form Trigger)" copies, so at least Sedlik, Crista Lopes, Al Vangura MVA, Katie Maxwell, Laura van de Laar, Mangiacarne and Steve White were mapped to older prompts. Nothing was run with them. **The fix:** the map now lists only the 4 experts whose prompt here is the exact workflow seen running in November and unchanged since the 2026-10-11 import (Al Vangura PL, Artur Sadowski, Wayne Evans, George Miller Surgical Oncology); the production workflow per expert is recorded in the private notes. **Why it matters:** an index or registry someone maintains by hand goes stale; what actually runs is the execution history (`search_workflow_executions`), then the most recently edited copy. Check that before calling any prompt "production".

## Out of scope for now

Superseded 2026-11-22: concurrency (worker threads), the PostgreSQL job queue and the VPS deploy are now being built (see Engineering decisions, tasks 001 to 007). Still out of scope: the OCR switch to our own GPU, the matchmaker, the gatekeeper and Smartlead. Earlier text: Async, concurrency, VPS deploy, job dispatcher, queue mode. Design so these fit later, do not build them now. (OpenRouter offers `deepseek/deepseek-v4.1-flash:batch` at about a third of the price; worth a look once async exists.)

## Status and open items

Engineering status only. Client, contract and business status, and the dated log up to 2026-11-22, are in `private/CLAUDE-private.md`.

2026-11-22:

- CLAUDE.md split (this file pushable, client notes in `private/CLAUDE-private.md`) and removed from `.gitignore`; committed as `8652d27 J:` (local, not pushed; the staged diff scanned clean).
- Task 008 set up: worktree `.worktrees/008` on branch `task/008` from `8652d27`, test database `enrichment_test_008`. Its task file now says: `--output-tab` not given means the run stores NULL and the export uses `Output run <id>` (the id does not exist yet when `create_run` is called).
- AGENTS.md/CLAUDE.md single-source change committed as `f16fab8 K:` (local, not pushed; scanned clean). The 006 and 008 worktrees were branched before it and still hold the old AGENTS.md until they merge.
- Task 006 set up to run alongside 008 (user request): worktree `.worktrees/006` on branch `task/006` from `8652d27`, no test database. Its dependency on 008 was dropped (its checks only need `--dry-run`). Docker Compose is v5.6.1 and names projects after the folder, so the junior must not `compose up/down` from the worktree (a second Postgres on 5433, or `down -v` deleting a volume): it checks the compose file with `docker compose --env-file ../../.env config`, the image with `docker run --network host --env-file ../../.env` against the existing dev database, and `backup.sh` with `COMPOSE_PROJECT_NAME=enrichment_automation_using_llm`. The full compose up (app + db) is checked on the VPS in task 007. Both 006 and 008 edit `README.md`, in different sections.
- Reviews of 006 and 008 (same day). 006 CLOSED, committed `7f0c34f L:` on `task/006` (Dockerfile on `python:3.13-slim` with uv 0.11.21 and `uv run --no-sync`, `.dockerignore` keeping secrets/`.cache`/`private`/`tasks`/`output` out of the image, compose `app` service with `env_file` `required: false` and `DATABASE_URL` on `db:5432`, `backup.sh` with `gunzip -t` and keep-14, `backups/` git-ignored); 247 tests; the senior ran the free dry run inside the image with `--network host` against the dev database: 248 rows, 246 cached, 2 new, same as outside Docker; user said go: merged into `main` as `c04c987 Merge task/006: Docker and backups` (local, not pushed), 247 tests pass on `main`; worktree, branch, the test dump in its `backups/` and the two local test images removed. The user's `.env` had `GOOGLE_SERVICE_ACCOUNT_JSON =` (space before `=`), which Docker's `--env-file` rejects (python-dotenv and Compose accept it); fixed at the user's request (now `GOOGLE_SERVICE_ACCOUNT_JSON=service_account.json`, no other line touched), and `docker run --env-file .env` now parses it. 008 SENT BACK (256 tests pass): `jobs.output_rows` is `jsonb`, which does not keep key order, so the export header came out `expert, row_index, case_name_short, ...`; fix = `format_output.BASE_COLUMNS` + `default_columns()` as the single source of column order, `build_table` puts every default column first (always all of them), then other keys sorted by name; 005's first-seen-order test is replaced on purpose. Lesson: any dict that goes through `jsonb` (job output rows, cached extracts) loses its key order; never rely on dict order after a database round trip.
- 008 fix accepted and task CLOSED: `format_output.BASE_COLUMNS` + `default_columns()` (base keys of `build_output_rows` come from `BASE_COLUMNS`), `build_table` = every default column first, then extras sorted by name; a test sends rows through the real test database and checks the CSV header. 260 tests. Committed `e332176 M:` on `task/008` (scanned clean), merges cleanly into `main` (`c04c987`). User said go: merged as `57cbf8b Merge task/008` (local, not pushed), 260 tests pass on `main`; worktree, branch and `enrichment_test_008` removed. The build tasks of this phase (001 to 006, 008) are done; next is 007.
- First real end-to-end run of the new system (user approved, free): ER sheet, `ariel_cohen_emergency_medicine`, `--workers 10 --max-cost 0.01`, run id 1. 248 jobs in 17 s, $0.00, 2 failures (the 2 formsite rows, `strip: no %PDF marker found`, checked beforehand to be the only uncached rows), 246 served from the Postgres cache, 0 lookups. Export: `output/run_1.csv` and a new tab `Output run 1` in the ER sheet (the user approved creating it), 404 data rows. Checked by reading it back: tab == CSV cell for cell, header starts with exactly `default_columns()`, rows in `row_index` order 2 to 249, and the same rows as the old `Output` tab except row 4, which the old tab holds as a `validate: outreach_one_liner is blank` error from 2026-10-08 and the new tab takes from a later cached answer (`not_fit`, no attorneys, blank case name). This proves sheet read, queue, workers, cache, export and the tab write together; it does not yet test paid calls under parallel load (task 007).
- CLAUDE.md committed as `78e83c2 N:` (local, not pushed).
- Task 007, first paid parallel runs (user approved, on the development machine first; VPS later). Premises sheet with `anthony_andre_slip_and_fall` (user's choice: with `david_smith_product_liability` only 2 of the 64 uncached rows were real PDFs, 62 were formsite links). Runs 2, 3, 4: 20 rows / 1 worker / 255 s / $0.1258; 20 rows / 5 workers / 143 s / $0.1304; 50 rows / 10 workers / 140 s / $0.3095. Total $0.566, about $0.0067 per paid row. No 429s or other provider errors; the only failures were 4 formsite rows; no OCR paid (17 scans reused stored text). Paid rows per minute 4.2, 8.4, 19.7: LLM latency per row rose under concurrency (median 8 s, 35 s, 19 s) and varies between runs, so the speed-up is not linear; one measurement only, more runs needed before quoting a rate. Export tabs `Output run 2/3/4` read back equal to their CSVs, default columns first, extra `accident_location_type` after. The Andre fit rules are agent-written and still unread by the user, so the 87 strong / 5 possible / 22 not-fit results are a load test, not reviewed output. Full table in `tasks/007-first-parallel-test.md`. Still open in 007: VPS deployment (no SSH entry on this machine; needs access or the user running the commands), then a 50-row run with 10 and 20 workers there.
- VPS setup steps written for the user to run (user request): `private/vps_setup_2026-11-22.md` (it names the client's sheet, so it stays private). Copy tracked files with `tar ... $(git ls-files)` over SSH (no GitHub push needed; checked: no secret or private file is tracked), copy `.env` and `service_account.json` with `chmod 600`, move the database with a `backup.sh` dump restored into the fresh db (instead of `db_tool.py init` + JSON import; carries the Andre extracts and runs 1 to 4; local counts 1,919 extracts, 88 OCR texts, 4 runs), free dry run (expect 86 cached, 287 new), then the two paid runs (rows 92 and 142, 50 rows each, 10 and 20 workers, $0.90 caps) only after agreement, and a 03:15 cron for `backup.sh`. The VPS is the Hostinger KVM VPS (user, 2026-11-22), most likely the one already running n8n; the setup file gained a step 0 (hPanel: SSH access as `root`, data-center location, RAM, adding this machine's `~/.ssh/id_ed25519.pub`; no firewall change needed). Open: the contract promises a US data center for the System's server, so the Hostinger location must be checked; it is acceptable for these tests only because n8n already processes the same data there. Changed with it: `docker-compose.yml` now publishes Postgres on `127.0.0.1:5433` only (it was every interface, which would expose the database on a VPS); the local container was recreated (volume kept) and a dry run still works. Not committed yet.
- VPS deployed (steps 3 to 8, senior over SSH, user approved): Hostinger KVM VPS, Ubuntu 24.04.3, Docker 29.0.2, Compose 2.40.3, 8 CPUs, 31 GB RAM, 378 GB free, also runs n8n (compose project `n8n`, untouched). Our compose project `enrichment` in `/root/enrichment`, Postgres `enrichment-db-1` on 127.0.0.1:5433, database restored from a local `backup.sh` dump (1,919 extracts, 88 OCR texts, 4 runs, 338 jobs, same as local), image built in 53 s, free dry run on the server gives the same plan as locally. This machine now has SSH key access to the VPS as root (user added it with `ssh-copy-id`). Step 9 done (user approved): run 5, 50 rows (33 paid) with 10 workers in 65 s, $0.1852, 30.6 paid rows a minute; run 6, 50 rows (39 paid) with 20 workers in 50 s, $0.2589, 46.3 paid rows a minute; no 429s, only formsite failures; tabs read back equal to their CSVs. The VPS is faster than the development machine (median LLM step 12 s vs 19 s at 10 workers). Step 10 done: root crontab (previously empty) runs `backup.sh` at 03:15 UTC, tested in a cron-like environment (2.4 MB dump). Task 007 CLOSED; total paid $1.010. Open follow-ups: (1) the data-center location of the Hostinger VPS (user to check in hPanel; the contract promises US hosting for production); (2) off-server backups (dumps stay on the server); (3) the Andre fit rules are agent-written and unreviewed, so the premises tabs `Output run 2` to `6` are load tests, not client output; (4) a larger run (hundreds of rows) before quoting a rate to the client.
- Pushed to GitHub on the user's word: `f49f23e..7aff993` (16 commits, `a63d589 D` to `7aff993 O`). Before pushing, the added lines of the whole range and every tracked file were scanned for client names, fees, sheet ids, the VPS hostname and emails: nothing new. Found in an OLDER, already-pushed file: `tests/test_email_lookup.py` lines 107 to 108 carry a real case's firm name and a real attorney email from the ER sheet (in a test of `email_check`). Fixed at the user's request: the three `email_check` tests that used real cases (a firm name and attorney email, a real attorney's general inbox, and a namesake's address) now use made-up firms and addresses with the same expected results; a search of all code and tests finds no real case, firm or attorney names left. The earlier commits on GitHub still contain them unless the history is rewritten (the user's call); making the repository private hides them.
- Task 009 (job board runner) reviewed: 309 tests pass; free dry run against the real 11/20/26 board read all 40 rows and FILE links, picked the 8 mapped experts, skipped 32 with a reason, wrote nothing; the 8 files failed with 403 (not yet shared). SENT BACK for one fix: the board stored `prompt_change: "stop"` but never checked it and ran with `redo_changed=False`, i.e. silently `--keep-old`, so after the production prompts are imported it would have served old-prompt answers. Fix asked: `--board` honours `--redo-changed`/`--keep-old`, default stop plans each file before IN PROGRESS and leaves a file with older-prompt rows `NOT STARTED` with a Progress note; the real mode goes into the run settings; the dry run shows prompt-changed counts. `prompt_change` setting mismatch lesson: a setting that is stored but never read is a bug waiting to happen; review that every stored setting has a reader.
- Task 009 fix accepted and CLOSED (315 tests), committed `330f204 R:` on `task/009`, merges cleanly; NOT merged yet (waiting for the user's go). The service account can now edit the job board (user shared it); the 40 input files are still 403 (the folder belongs to the client and must be shared by him). n8n MCP is connected and 140 workflows are visible. `prompts/expert_map.csv` corrected to 4 verified experts (see the lesson "Wrong source of truth for production prompt"); not committed yet. Next: import the production prompts (latest "[Sub-workflow]"/"(Form Trigger)" copies, the ones seen in the November execution history first) and rebuild the map; and agree with the user which experts/weeks our system takes over, because the team is running the 11/20/26 week in n8n right now and both systems write the same `Output` tab.
- Task 009 merged (user go): `main` fast-forwarded to `330f204`, 315 tests pass; worktree, branch and `enrichment_test_009` removed. Production prompt import STARTED (user go), paused: an SSH export of all n8n workflows on the VPS was refused by the tool permission check, so workflows are fetched through the n8n MCP, where each detail result is 50 to 100k chars and some come back inline (too heavy for more than a few per turn). 9 production prompts fetched and saved raw (the `chainLlm` node text, leading `=` stripped) in `private/n8n_prod_prompts_2026-11-22/<workflow id>.txt` (git-ignored): Ariel `g9KpoEC4TaG8nBgW`, David Smith `ULh1o40hQf3lhCvM`, Crista Lopes `wyPwJqK23kZSuBKC`, Sedlik `j9Et6FMOKR6amNs8`, Al Vangura MVA `JDXKVJ9I6qqPHOLH`, Carl Berkowitz `2E81xVrvyM27hbeL`, Stolzberg `MmzFFNJSHgSjo3l4`, Sameer Somal `O1wVHZXcpyxIG49e`, Wayne Evans `gyhvOuwYmaEbyxAm`. Check against the pipeline's prompt rules: only Ariel, Wayne Evans and Crista fit as written (placeholder conversion only); Stolzberg and Somal rename `case_name_short`; Vangura MVA and David Smith return a null one-liner on not_fit and lack the `Return EXACTLY this JSON structure:` line, David Smith also adds a 4th fit value `requires_manual_review` and `recommended_expert_scope`; Sedlik has no strong/possible/not_fit scale, fit_reason or confidence_score; Carl Berkowitz has no fit scoring at all and a field typo `case_name_short_carl_carl` (so n8n's own output leaves case_name_short blank). Also seen: production n8n `Format Final Output` code backfills a deterministic one-liner when the model leaves it blank and shares firm phone/address across attorneys; our pipeline does neither, so outputs will differ beyond the prompts. Open for the user: faithful import (placeholder syntax only, reproduces production including its quirks) vs normalizing as on 2026-10-11 (format fixes, closer to our rules, diverges from production); and whether to allow the read-only SSH export for the remaining ~14 workflows.
- `main` was at `53fa475` before the 006 and 008 merges; now `78e83c2` (local, not pushed). Commits since the last push (`f49f23e`): `a63d589 D` AGENTS.md + opencode config, `93eaec8 E` task 001, `70f055d F` task 002, `f3ae610 G` task 003, `983d1c6` merge, `8422d7d H` task 005, `d7b4da6 I` task 004, `53fa475` merge. 247 tests pass on `main` with `TEST_DATABASE_URL` set to the local `enrichment_test` database.
- Tasks: 001 (Postgres + schema), 002 (cache in Postgres; the dev database holds the imported 1,835 extracts and 88 OCR texts), 003 (job queue), 004 (parallel workers, `--workers`, `--resume`), 005 (export building blocks) are CLOSED and merged. Next: 008 (export every run to its own tab and a CSV, `--export`), then 006 (Docker + VPS), then 007 (first paid parallel run, senior with the user).
- No worktrees open. Local Postgres: container `enrichment_automation_using_llm-db-1`, port 5433, dev database from `DATABASE_URL`, test database `enrichment_test`.
- Note: since task 004 the run no longer writes to Google Sheets at all; results stay in the database until task 008 adds the export. Do not use `main.py` for real work until 008 is merged.

Open engineering items (carried over):

- 2 cache entries have `expert_fit`, `fit_reason`, `confidence_score` and `case_name_short` all null; `validate_extract` lets an extract with no scoring through. Options: make a missing `expert_fit` a `validate:` error or an `extract_warning`, and redo those 2 (about $0.01 to $0.04). User's call.
- `LLM_MAX_RETRIES = 0` turns transient OpenRouter failures (2 of 53 calls on 2026-10-08) into failed rows. Retrying connection errors only would usually be free. User's call.
- Email lookup: Cloudflare-protected firm sites return nothing; adding case name, court or a known firm domain to the lookup prompt would cut namesakes. Prompt wording is the user's, so the user decides.
- Some firm names come back all caps; possible prompt tweak, user's call.
- `cache_tool.py` stats/prune still read `.cache/` JSON, not the database (later task). `sheets.write_rows` is kept until the first real parallel run (task 007).
- Agent-written prompt wording from 2026-10-11 (Prison Medicine one-liner block, fit criteria for Kit Darby, Andre, MEDILEX, Steve White, the Sedlik and Morhaim mappings, Crista's value list, the Ron Berman prompt) still needs the user's read before a paid run with those experts.
