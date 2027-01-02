import os

from dotenv import load_dotenv

load_dotenv()

# ---------- Secrets (from .env, fail loudly if missing) ----------

GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
if not GOOGLE_SERVICE_ACCOUNT_JSON:
    raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON environment variable is not set.")

MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY")
if not MISTRAL_API_KEY:
    raise ValueError("MISTRAL_API_KEY environment variable is not set.")

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
if not OPENROUTER_API_KEY:
    raise ValueError("OPENROUTER_API_KEY environment variable is not set.")

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL environment variable is not set.")

# Grafana's read-only database role. It stays empty until `db_tool.py grafana-reader` is run,
# and that command fails loudly while it is empty. The pipeline itself never needs it.
GRAFANA_DB_PASSWORD = os.getenv("GRAFANA_DB_PASSWORD", "")

# Smartlead is read only and only smartlead_tool.py needs it, so a machine without the key still
# imports config for the pipeline. The copy command fails loudly while it is empty.
SMARTLEAD_API_KEY = os.getenv("SMARTLEAD_API_KEY", "")

# HubSpot is read only and only hubspot_tool.py needs it, so a machine without the key still
# imports config for the pipeline. The copy command fails loudly while it is empty.
HUBSPOT_SERVICE_KEY = os.getenv("HUBSPOT_SERVICE_KEY", "")

# ---------- Settings ----------

DOWNLOAD_TIMEOUT = 30
# When a PDF is read as a scan, measured on 803 real documents on 2026-11-25. An average per page is
# not enough: a court stamp on every page of a scan is 120 to 600 visible characters. Real complaint
# pages have 1,300 to 2,000.
MIN_CHARS_PER_REAL_PAGE = 600
MIN_COMMON_WORD_SHARE = 0.1
# Fewer real pages than this share, and fewer than ENOUGH_REAL_PAGES of them: a scan. A complaint
# with many scanned exhibits behind it has enough real pages and is not paid for.
MIN_REAL_PAGE_SHARE = 0.3
ENOUGH_REAL_PAGES = 10
MAX_TEXT_CHARS = 250000
MISTRAL_OCR_MODEL = "mistral-ocr-2512"
MISTRAL_OCR_COST_PER_PAGE = 0.002  # $2 per 1,000 pages, standard API price (not batch)
# Which reader reads a scan. "mistral" is the paid API and stays the default; "local" is our own
# PaddleOCR-VL service on the GPU server, which costs nothing per page.
# Set per server in .env: only the GPU server, where the service runs, says "local".
OCR_BACKENDS = ("mistral", "local")
OCR_BACKEND = os.getenv("OCR_BACKEND") or "mistral"
if OCR_BACKEND not in OCR_BACKENDS:
    raise ValueError(f"OCR_BACKEND must be one of {OCR_BACKENDS}, not {OCR_BACKEND!r}.")
LOCAL_OCR_URL = "http://host.docker.internal:8200"
LOCAL_OCR_TIMEOUT = 1800  # seconds for one document, waiting in the service's queue included
LOCAL_OCR_UNREACHABLE_WAITS = (30,)
LOCAL_OCR_BUSY_WAITS = (30, 60)
LOCAL_OCR_PROVIDER = "paddleocr-vl-local"
LOCAL_OCR_HEALTH_TIMEOUT = 10
# The one exception to one attempt per paid call (user decision 2026-11-24): Mistral may refuse
# an OCR call with HTTP 503 when it is overloaded. Wait these seconds, then try once per entry.
OCR_BUSY_WAITS = (15, 45)
SHEETS_BATCH_SIZE = 500
SHEETS_MAX_CELLS_PER_WRITE = 50000  # keeps one write request to a few MB; long summaries make cells large
SHEETS_RETRY_WAITS = (5, 10, 20, 40)  # seconds to wait after a 429; 75 s in total, longer than Google's one-minute window
SHEETS_SERVER_ERRORS = (500, 502, 503, 504)  # Google failed, not our request: the same call may work a moment later
SHEETS_SERVER_ERROR_WAITS = (5, 15, 30, 60)  # seconds to wait after one of them, only on a call that is safe to repeat
SHEETS_RECONNECT_WAITS = (1, 5, 15)  # seconds to wait after a dropped connection, only on a call that is safe to repeat
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
EXTRACT_MODEL = "deepseek/deepseek-v4.1-flash"
# 204 real answers: the highest was about 29,000 output tokens ($0.048 at $1.20 per million).
# 40,000 leaves headroom and stops a runaway: one complaint spent about 72,000 reasoning tokens
# twice and still answered nothing. Reasoning tokens count toward this limit.
EXTRACT_MAX_TOKENS = 40000
# About 0.25% of replies come back wrapped as {"type": ..., <one of these>: answer} (40 of 64,600
# extract and reader calls, 2026-11-24 to 2026-12-02); the answer inside is used. Only the wrapper
# keys seen in real replies are listed. A bare {"type": ...} stub has no answer and stays an error.
REPLY_WRAPPER_KEYS = ("content", "response", "data", "value", "payload")
# One neutral reading per complaint for the matchmaker: a summary, the attorneys and the case
# data, written by a call that knows no expert. About 11,000 tokens in, roughly $0.003 a case.
# The version is a fingerprint of the prompt and the model, so a changed prompt reads again.
READER_PROMPT_PATH = "prompts/reader.txt"
READER_MODEL = EXTRACT_MODEL
READER_MAX_TOKENS = 16000
READER_SUMMARY_MIN_CHARS = 200
ESTIMATED_COST_PER_READING = 0.0035
# Screening: which kinds of experts are worth looking for, from the sheet's own row and no PDF.
# One shared prompt, one guidance file per category beside it, one result per category and radar link.
SCREENING_DIR = "prompts/screening"
SPECIALTY_GROUPS_PATH = "prompts/screening/specialty_groups.json"
EXPERT_TITLES_PATH = "prompts/screening/expert_titles.json"
SCREENING_MODEL = EXTRACT_MODEL
SCREENING_MAX_TOKENS = 16000  # reasoning counts; a limit of 8,000 cut off a third of the matchmaker's calls
# Measured on 1,097 employment rows (2026-12-21): $0.0016 a row with a summary, $0.0003 without one
ESTIMATED_COST_PER_SCREENING = 0.002
ESTIMATED_COST_PER_THIN_SCREENING = 0.0005
SCREENING_PROGRESS_EVERY = 500
SCREENING_CASE_TAB = "Screening results"
# The job board names each sheet by its category; each name has a guidance file in SCREENING_DIR
SCREENING_CATEGORIES = {
    "Employment and Wages": "employment_wages",
    "IP and Digital Evidence": "ip_digital_evidence",
    "Financial and Regulatory": "financial_regulatory",
    "Commercial and Professional Liability": "commercial_professional_liability",
    "Estates and Family": "estates_family",
    "Environmental and Contamination": "environmental_contamination",
    "Consumer Claims": "consumer_claims",
    "Insurance and Property Loss": "insurance_property_loss",
    "Construction and Property": "construction_property",
}
SCREENING_SHORTLIST_TAB = "Specialty shortlist"
SCREENING_MISSING_TAB = "No Experts Found"
EMAIL_LOOKUP_MODEL = "perplexity/sonar"
# The matchmaker reads one summary and ranks the experts. It uses the same allowed providers as
# the expert prompts, one attempt, and a small output limit because it returns a short list.
MATCH_MODEL = EXTRACT_MODEL
MATCH_MAX_TOKENS = 8000
MATCH_MAX_MATCHES = 8
ESTIMATED_COST_PER_MATCH = 0.002
ESTIMATED_COST_PER_MATCH_ROW = 0.025  # a whole complaint nobody read yet: reading, match, 5 prompts or a few more, its share of OCR and lookups. Not measured yet
MATCH_MISSES_PATTERN = "output/match_misses_{engine}.csv"

# A match run has no expert file: the name it stores in runs.expert, so a resume and an export
# know it is a match run. The reader and Jev choose the experts, and their prompts are run.
MATCH_RUN_EXPERT = "match"

# Checking the pairs nobody has judged. A pair is a saved Jev probability for an expert the answer
# key never judged. The bands are strong, possible and below the fit threshold; below still needs
# p1 + p2 to reach MATCH_CHECK_BELOW_MIN. The per-expert cap keeps one expert from filling a band.
MATCH_CHECK_BELOW_MIN = 0.1
MATCH_CHECK_STRONG_TOTAL = 60
MATCH_CHECK_POSSIBLE_TOTAL = 30
MATCH_CHECK_BELOW_TOTAL = 20
MATCH_CHECK_PER_EXPERT = 4
ESTIMATED_COST_PER_CHECK = 0.0035
MATCH_CHECK_WRONG_PATH = "output/match_check_wrong.csv"
LLM_TIMEOUT = 180
LLM_MAX_RETRIES = 0  # one attempt per paid call, a retry can double the bill

# Jev is a decision model: one score question per expert, a probability per level. It is reached
# through its own alpha endpoint, not the chat call. The model is pinned, never the alias. The
# provider rule allows only the no-retention endpoint, and the price is per million input tokens
# with no charge for output. The thresholds only turn stored probabilities into predictions, so
# changing one costs nothing.
DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
JEV_MODEL = "typesafe/jev-1.14"
JEV_PROVIDER = {
    "only": ["typesafe/zdr"],
    "zdr": True,
    "data_collection": "deny",
    "allow_fallbacks": False,
}
JEV_PROVIDER_NAMES = ("TypeSafe",)
JEV_TIMEOUT = 60
JEV_FIT_THRESHOLD = 0.3
JEV_STRONG_THRESHOLD = 0.5
# The user's choice (2026-12-01, was 3 since 2026-11-24): the first five ranked experts, then every
# apart expert, get the full prompt. On 8,237 complaints of one board week best 3 kept 82.4% of the
# strong fits Jev found and best 5 kept 98.7%, for about 0.8 more paid prompts a complaint.
MATCH_FULL_PROMPTS = 5
# The user's choice (2026-12-02): a ranked expert past the first five also gets the full prompt when
# the matchmaker's confidence is at least this (percent). On 225 mixed complaints that added 18
# prompts on 14 complaints, 7 of the 11 with a saved answer a fit (rank 5: about 51%).
MATCH_SURE_CONFIDENCE = 95
# A broad expert fits most complaints, so it is left out of the ranked list and added after it.
# It takes no place from another expert and its own pair counts in no rank. Each one has its own
# fit cut-off (p1 + p2): it is predicted at that cut-off whatever JEV_FIT_THRESHOLD says, and below
# it appears nowhere. Two broad experts took 47 of the 124 best-3 places in the first match run
# (2026-11-24), which pushed the narrower ones out.
MATCH_APART = {
    "medilex_medical": 0.3,
    "raphael_sadiwa_life_care_planner": 0.7,
    "simon_dardashti_pain_management": 0.9,
}
# An expert whose match-run rows are written from the neutral reading already paid for, not from its
# own prompt. MEDILEX accepts almost every complaint, its prompt writes no fit label, and the reader
# already has the same attorneys and case fields. Its prompt still runs in an expert run or on the
# board.
MATCH_FROM_READING = ("medilex_medical",)
# Experts the matchmaker does not rank (user, 2026-12-13). Kenneth Solomon's slip and fall prompt is
# Andre's word for word, so the two would take two of the best places with the same answer. A
# left-out expert still has its prompt loaded and is asked as the home expert of its own file.
MATCH_LEFT_OUT = ("kenneth_solomon_slip_and_fall",)
# Jev's own match limit. DeepSeek keeps MATCH_MAX_MATCHES, which is part of its version.
JEV_MAX_MATCHES = 8
DECISIONS_PRICE_PER_MILLION = 0.042
# Not measured: about 14,000 input tokens (41 questions) at the list price. The two engines keep
# separate estimates.
ESTIMATED_COST_PER_JEV_MATCH = 0.0006
# A screened sheet is matched with every HubSpot expert we may use (about 300 questions a complaint).
# A title says less than a written profile, so the cut-off is higher: at 0.5 it found 97% of the
# strong fits with a bio and 79% without one (2026-12-24, 419 judged complaints).
HUBSPOT_FIT_THRESHOLD = 0.5
# The key under which a queued row carries the experts its screening named.
SCREENED_EXPERTS_KEY = "screened_experts"
# The expert the case needs, in the words of an email, for the cases none of our experts suits
SCREENED_SPECIALTY_KEY = "screened_specialty"
ESTIMATED_COST_PER_HUBSPOT_MATCH = 0.004

# The user chooses which providers may answer, and a change needs a look at their location and
# data policy first. A request is only sent to these endpoints, in the US, that keep nothing
# (zdr) and refuse data collection. OpenRouter fails the request when no endpoint matches; it is
# never sent anywhere else. The last one runs at fp4 and only answers when the others cannot.
EXTRACT_PROVIDER = {
    "only": ["coreweave/fp8", "inference-net/us", "open-inference/fp4"],
    "order": ["coreweave/fp8", "inference-net/us", "open-inference/fp4"],
    "quantizations": ["fp8", "fp4"],
    "zdr": True,
    "data_collection": "deny",
    "require_parameters": True,
}
EXTRACT_PROVIDER_NAMES = ("CoreWeave", "InferenceNet", "OpenInference")
LOOKUP_PROVIDER = {"only": ["perplexity"], "zdr": True, "data_collection": "deny"}
LOOKUP_PROVIDER_NAMES = ("Perplexity",)

# The two monthly amounts every paid command checks against. The stop amount starts no new paid
# work in any command; the alert amount only writes a warning. A stored row in spending_limits wins
# over these, so they can be changed with db_tool.py limits without a new deploy.
MONTHLY_ALERT_USD = 1600.0
MONTHLY_STOP_USD = 2000.0
# A reservation left by a killed process is ignored after this many seconds, so a resume can go on.
BUDGET_RESERVATION_SECONDS = 900
# What one paid call reserves before it starts. The actual bill is recorded when the call ends, so
# a call that costs more than this still counts in full and blocks the next admission.
ESTIMATED_OCR_COST = 0.05  # a scan, measured at about $0.050 per row over 258 rows
ESTIMATED_LOOKUP_COST = 0.005  # not measured; a Perplexity sonar answer is a few tenths of a cent

# Database
DB_POOL_SIZE = 12
WORKERS = 10  # parallel row workers; each one waits on HTTP most of the time
STEP_DETAIL_MAX_CHARS = 200  # job_steps.detail is one line; longer text is cut here

# PDF text is read in short lived child processes, so one slow PDF holds up nothing else
NATIVE_TEXT_PROCESSES = 6  # for an 8 CPU server that also runs other programs
NATIVE_TEXT_TIMEOUT = 300  # seconds; the slowest real PDF took 148 s alone on the server; a PDF still running after this is killed and the row fails
NATIVE_TEXT_MAX_MEMORY_MB = 2048  # a child that needs more address space than this is killed
NATIVE_TEXT_WAIT_DETAIL_MS = 1000  # a shorter wait for a free slot is not worth the step detail

# Email lookup only runs on cases the expert's rule says are worth paying for
EMAIL_LOOKUP_RULES_PATH = "prompts/email_lookup_rules.json"

# Which complaints a tab can fit, from its Claims column. One entry per expert. A run with
# --claims-filter reads the sheet's own text first, leaves out the claims that cannot fit, and
# reads only the native text of the unlikely ones, so no scan is paid for on a guess.
CLAIMS_FILTERS_PATH = "prompts/claims_filters.json"
SCAN_NOT_READ_ERROR = "ocr: scan not read (--claims-filter)"

# email_check on looked up emails. A flag for review, nothing is rejected.
GENERIC_EMAIL_PREFIXES = (
    "info", "contact", "office", "admin", "intake", "hello", "mail", "reception",
    "staff", "frontdesk", "help", "inquiries", "enquiries", "law", "attorneys",
)
# Words ignored when comparing a firm name to an email domain
FIRM_NAME_STOPWORDS = (
    "the", "and", "law", "laws", "lawyer", "lawyers", "firm", "group", "office", "offices",
    "llc", "llp", "pllc", "lpa", "associates", "attorney", "attorneys", "legal", "partners", "inc",
)

# Sheet defaults. The sheet itself comes from --link, the input tab from the link's gid or --input-tab.
# Each run gets its own tab unless --output-tab names one.
OUTPUT_TAB_PATTERN = "Output run {run_id}"
NOT_FIT_TAB_PATTERN = "Not a fit run {run_id}"
RETRY_OUTPUT_TAB_PATTERN = "Output run {run_id} retry {attempt}"
COMPLAINT_LINK_COLUMN = "Complaint Link"
WRITE_EVERY_ROWS = 10

# Job board: the week tab holds one row per expert file. Only NOT STARTED rows are picked up.
BOARD_FILES = 5  # files processed at the same time on the board
BOARD_PROGRESS_SECONDS = 15  # one live Progress cell write per file per this many seconds
BOARD_OUTPUT_TAB = "Output"
EXPERT_MAP_PATH = "prompts/expert_map.csv"
BOARD_STATUS_WAITING = "NOT STARTED"
BOARD_STATUS_RUNNING = "IN PROGRESS"
BOARD_STATUS_DONE = "DONE"
BOARD_STATUS_ERROR = "ERROR"

# Grafana reads through its own role, which may select the three views and nothing else.
GRAFANA_READER_ROLE = "grafana_reader"
GRAFANA_READER_CONNECTION_LIMIT = 5
GRAFANA_READER_STATEMENT_TIMEOUT = "15s"

# Smartlead history copy. The account allows 60 requests a minute and 1,000 an hour; these leave
# headroom. Pacing counts every attempt, including a request that was retried.
SMARTLEAD_BASE_URL = "https://server.smartlead.ai/api/v1"
SMARTLEAD_PER_MINUTE = 50
SMARTLEAD_PER_HOUR = 900
SMARTLEAD_EXPORT_TIMEOUT = 180  # a 10 MB leads export took 9 s on a quiet morning
SMARTLEAD_PAGE_TIMEOUT = 120
SMARTLEAD_CSV_FIELD_LIMIT = 10_000_000  # a single CSV field over 131,072 bytes is otherwise a csv.Error
SMARTLEAD_MAX_TRIES = 3  # one request and at most two retries
SMARTLEAD_RETRY_WAIT = 61  # seconds; the account window is 60 s
SMARTLEAD_RETRY_STATUSES = (429, 500, 502, 503, 504)
SMARTLEAD_EMAIL_PAGE = 1000  # the largest limit the statistics endpoint allows
SMARTLEAD_MAX_FAILURES_IN_A_ROW = 3

# HubSpot experts copy. Read only, so a 429, a 5xx or a dead connection may be tried again. The
# account allows about 5 requests a second, the copy stays under 4. A search query can page through
# 10,000 results; the copy stops before the search limit so a growing account is never read short.
HUBSPOT_BASE_URL = "https://api.hubapi.com"
HUBSPOT_TIMEOUT = 60
HUBSPOT_PER_SECOND = 4
HUBSPOT_MAX_TRIES = 3  # one request and at most two retries
HUBSPOT_RETRY_WAIT = 10  # seconds
HUBSPOT_RETRY_STATUSES = (429, 500, 502, 503, 504)
HUBSPOT_SEARCH_LIMIT = 200  # the largest page the contacts search allows
HUBSPOT_SEARCH_MAX = 9000  # above this the search cannot page through every match
HUBSPOT_MAX_UNREADABLE = 10  # more unreadable records than this stop the copy before it writes
# The expert properties. w9 and documents are tax and private files and are never copied.
HUBSPOT_EXPERT_PROPERTIES = (
    "hs_object_id", "firstname", "lastname", "email", "phone", "mobilephone", "company",
    "jobtitle", "city", "state", "country", "website", "linkedin_account", "lifecyclestage",
    "hs_lead_status", "attorney_type", "expert_specialty", "expert_bio", "cv", "cleaned_cv",
    "fee_schedule", "hourly_rate", "referral_fee", "litigation_history",
    "last_case_involvement", "createdate", "lastmodifieddate", "active_retainer",
)
# The six signs, in this order: a contact is an expert when any one of them is present. The last
# one, the client's "Active retainer" checkbox, is read by a second search, because HubSpot allows
# at most five OR groups in one search and the first five fill them.
HUBSPOT_EXPERT_SIGNS = ("expert_type", "bio", "cv", "hourly_rate", "referral_fee", "retainer")

# The gatekeeper decides who may be emailed. It never sends anything: it only writes a CSV.
# An address emailed less than this many days ago is left alone; exactly this many days is allowed.
MIN_DAYS_BETWEEN_EMAILS = 14
# "Not interested" is not a block sign (client decision 2026-12-08: such a lawyer may be emailed
# again about a new case). Set True to make it one.
BLOCK_NOT_INTERESTED = False
# Experts the client holds back until they are confirmed (client, 2026-12-13): a fitting case of
# theirs is never emailed and never takes an address from another expert's case.
HELD_EXPERTS = (
    "doug_seeman_entomology",
    "rick_larkin_emergency_management",
    "simon_dardashti_pain_management",
    "tim_martin_mining_safety",
    "veronica_carullo_pediatric_anesthesiology",
)
# The same people under the name they have in HubSpot: a screened sheet's match run names an expert
# whose contact is not linked to a prompt that way.
HELD_EXPERT_NAMES = ("Doug Seeman", "Simon Dardashti", "Tim A Martin")
BLOCK_CATEGORIES = ("do not contact", "wrong person", "pro se")
NOT_INTERESTED_CATEGORY = "not interested"
# A reply in one of these categories makes an address warm. The names come from Smartlead and are
# compared trimmed and in lower case.
WARM_CATEGORIES = (
    "Interested",
    "Information Request",
    "Meeting Request",
    "CV Requested",
    "Call with Expert Requested",
    "Call with EWG Requested",
    "Needs Expert For Another Case/Specialty",
    "Case Settled",
    "Not for this case",
)
# A prompt key in this list belongs to the sub-account. It is a separate world: only its own signs
# block it, plus unsubscribes and BLOCKED leads from the main account.
SUB_EXPERTS = ("medilex_medical",)
# Which campaign belongs to which expert. Ship it empty: without an entry the older case rule
# cannot apply and the report says so.
CAMPAIGN_EXPERTS_PATH = "prompts/campaign_experts.json"
# The gatekeeper warns when the mailing history copy is older than this, because then its answer
# may be out of date.
GATE_HISTORY_MAX_AGE_HOURS = 24
# Every gatekeeper query has this statement timeout. The copy holds 600,000 emails; a query that
# cannot answer in this time is a database error, never a guess.
GATE_STATEMENT_TIMEOUT = "15s"
GATE_REPORT_PATTERN = "output/gate_run_{run_id}.csv"
GATE_BATCH_REPORT_PATTERN = "output/gate_runs_{first}-{last}.csv"
GATE_MAX_RUNS = 200

# Local paths
OUTPUT_DIR = "output"
PROMPTS_DIR = "prompts"
EXPERTS_DIR = "prompts/experts"
ONELINER_FALLBACKS_PATH = "prompts/oneliner_fallbacks.json"
CACHE_DIR = ".cache"
CACHE_MAX_AGE_DAYS = 90  # cache_tool.py prune default: entries not written or used for this many days
# Complaint texts and answers are kept this many days after they were made, then deleted. There is
# no option for a shorter time. Costs, times, run history and the Smartlead copy stay for ever.
RETENTION_DAYS = 90
RETENTION_BATCH_ROWS = 1000  # rows per transaction; a purge is safe to stop and start again
OCR_CACHE_DIR = ".cache/ocr"  # OCR text by PDF link, reused when a prompt changes so OCR is never paid twice
ESTIMATED_COST_PER_ROW = 0.015  # for the run plan only; a 258 row trial averaged $0.0085 per native PDF, $0.050 per scan, $0.015 over all paid rows
ESTIMATED_LLM_COST_PER_ROW = 0.0085  # a native PDF with no OCR, measured on the same 258 row trial
RETRY_MAX_ATTEMPTS = 3  # --retry-failed leaves out a row that already failed this many times
# --retry-failed leaves out a row whose PDF never came back: the link may not exist (user, 2026-12-01)
RETRY_NO_PDF_STEPS = ("download:", "strip:")
NON_PDF_HOSTS = ("formsite.com",)  # links on these hosts never hold a PDF; they fail at strip: for free
