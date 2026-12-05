import glob
import itertools
import os
import re
import unittest

from enrichment.config import PROMPTS_DIR
from enrichment.extract import build_extract_prompt
from enrichment.fit_field import schema_after_return_heading
from enrichment.format_output import ATTORNEY_FIELDS, build_output_rows, format_value

INPUT_ROW = {"row_index": 7, "Complaint Link": "https://x.com/a.pdf", "Case Name": "Smith"}
PDF_OK = {"text": "body", "source": "native", "error": None}

# Every known difference between the production prompts and our house style, filled from the
# prompts as they are. An entry is a documented production quirk, not an approval: when a prompt
# gains or loses a deviation the set no longer matches and this test fails until someone looks.
PRODUCTION_DEVIATIONS = {
    "al_vangura_motor_vehicle": {"no_hard_coded_opener"},
    "al_vangura_product_liability": {"no_hard_coded_opener", "shared_case_name_format"},
    "amanda_sedlik_ehr_nurse_consultant": {"fit_scale_triggers_email_lookup", "no_hard_coded_opener"},
    "anthony_andre_slip_and_fall": {"fit_scale_triggers_email_lookup", "not_a_near_copy"},
    "artur_sadowski_police_procedures": {"no_drafting_leftovers", "shared_case_name_format", "shared_column_names"},
    "bob_kingsbery_fencing_livestock": {"no_hard_coded_opener", "shared_column_names"},
    "bob_stolzberg_legal_malpractice": {"no_hard_coded_opener", "shared_column_names"},
    "carl_berkowitz_transportation_safety": {"fit_scale_triggers_email_lookup", "shared_column_names"},
    "cassandre_voltaire_wound_care": {"fit_scale_triggers_email_lookup"},
    "crista_lopes_ai_software_ip": {"no_hard_coded_opener", "one_outreach_section"},
    "darrin_mangiacarne_addiction_medicine": {"no_drafting_leftovers", "no_hard_coded_opener"},
    "david_smith_product_liability": {"no_hard_coded_opener", "shared_case_name_format"},
    "doug_seeman_entomology": {"no_hard_coded_opener"},
    "dr_phil_beron_med_mal": {"no_hard_coded_opener", "shared_case_name_format"},
    "dr_phil_beron_product_liability": {"shared_case_name_format"},
    "elevators_escalators": {"shared_case_name_format"},
    "gary_white_retail": {"no_drafting_leftovers", "no_hard_coded_opener", "shared_case_name_format"},
    "george_miller_surgical_oncology": {"no_hard_coded_opener", "shared_case_name_format", "shared_column_names"},
    "jeffrey_grusenmeyer_forensic_architect": {"no_hard_coded_opener"},
    "jim_wheeler_obgyn": {"fit_scale_triggers_email_lookup", "shared_column_names"},
    "john_bornsworth_arborist": {"no_hard_coded_opener"},
    "john_jarrell_metallurgy": {"no_hard_coded_opener"},
    "katie_maxwell_family_medicine": {"no_hard_coded_opener", "shared_column_names"},
    "keith_chamberlin": {"no_drafting_leftovers", "shared_column_names"},
    "kenneth_solomon_slip_and_fall": {"fit_scale_triggers_email_lookup", "not_a_near_copy"},
    "kit_darby_aviation": {"fit_scale_triggers_email_lookup"},
    "laura_van_de_laar_ent": {"no_hard_coded_opener"},
    "medilex_medical": {"fit_scale_triggers_email_lookup"},
    "nick_spallone_car_wash": {"no_hard_coded_opener"},
    "paul_johnson_construction_defects": {"no_hard_coded_opener", "shared_case_name_format", "shared_column_names"},
    "phil_simmons_real_estate": {"no_hard_coded_opener"},
    "prison_medicine": {"fit_scale_triggers_email_lookup", "shared_case_name_format", "shared_column_names"},
    "raphael_sadiwa_life_care_planner": {"no_drafting_leftovers", "shared_case_name_format"},
    "raphael_sadiwa_physical_therapy": {"no_drafting_leftovers", "shared_case_name_format"},
    "richard_brue_hospitalist": {"fit_scale_triggers_email_lookup", "shared_column_names"},
    "rick_larkin_emergency_management": {"no_hard_coded_opener"},
    "rob_wallace_trademark": {"no_drafting_leftovers", "shared_case_name_format"},
    "ryan_dahlstrom_dram_shop": {"no_hard_coded_opener"},
    "sam_morhaim_periodontics": {"fit_scale_triggers_email_lookup", "shared_column_names"},
    "sameer_somal_defamation_valuations": {"shared_column_names"},
    "sandra_clark_andrew_zimbaldi_property_management": {"no_drafting_leftovers", "shared_case_name_format"},
    "steve_white_forensic_pathology": {"fit_scale_triggers_email_lookup"},
    "tim_martin_mining_safety": {"no_hard_coded_opener"},
    "wayne_evans_gymnastics": {"no_hard_coded_opener"},
}

DRAFTING_LEFTOVERS = [
    r"SAME AS (YOUR )?ORIGINAL",
    r"contentReference",
    r"oaicite",
    r"\]\(https?://",
    r"^Yes\. I",
    r"^This version is tailored",
    r"^Paste this",
]
NEAR_COPY_RATIO = 0.9
OUTREACH_HEADER = r"^#* *OUTREACH ONE[- ]LINER RULES"


def read_prompt(path: str) -> str:
    with open(path, encoding="utf-8") as file:
        return file.read()


def expert_prompt_paths() -> list[str]:
    return sorted(glob.glob(os.path.join(PROMPTS_DIR, "experts", "*.txt")))


def prompt_key(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def uses_shared_column_names(schema: dict) -> bool:
    if "case_name_short" not in schema or "outreach_one_liner" not in schema:
        return False
    if "confidence" in schema:
        return False
    for key in schema:
        if key.startswith("case_name_short") and key != "case_name_short":
            return False
    return True


def uses_the_fit_scale_that_triggers_email_lookup(text: str, schema: dict) -> bool:
    for key in ("expert_fit", "fit_reason", "confidence_score"):
        if key not in schema:
            return False
    for value in ("strong_fit", "possible_fit", "not_fit"):
        if value not in text:
            return False
    return True


def hard_codes_first_opener(text: str) -> bool:
    if "If template 1" in text or "is not used by this prompt" in text:
        return False
    hard_coded = text.count('"I came across [CASE_NAME]') - text.count('1. "I came across [CASE_NAME]"')
    return hard_coded != 0


def house_style_violations(text: str, schema: dict) -> set[str]:
    """House-style checks that production prompts are allowed to miss only when listed above."""

    violations = set()
    if "Party A v Party B" not in text:
        violations.add("shared_case_name_format")
    if not uses_shared_column_names(schema):
        violations.add("shared_column_names")
    if not uses_the_fit_scale_that_triggers_email_lookup(text, schema):
        violations.add("fit_scale_triggers_email_lookup")
    for pattern in DRAFTING_LEFTOVERS:
        if re.search(pattern, text, re.MULTILINE):
            violations.add("no_drafting_leftovers")
            break
    if hard_codes_first_opener(text):
        violations.add("no_hard_coded_opener")
    if len(re.findall(OUTREACH_HEADER, text, re.MULTILINE | re.IGNORECASE)) > 1:
        violations.add("one_outreach_section")
    return violations


class TestSchemaAfterReturnHeading(unittest.TestCase):

    def test_schema_is_found_after_a_return_structure_heading(self):
        text = ('Rules first.\nRETURN STRUCTURE\n'
                '{"attorneys": [{"first_name": null}], "case_name_short": null}\nPDF {{pdf_text}}')
        self.assertEqual(
            schema_after_return_heading(text),
            {"attorneys": [{"first_name": None}], "case_name_short": None},
        )

    def test_schema_is_found_after_the_other_headings_production_uses(self):
        headings = [
            "Return EXACTLY this JSON structure:",
            "# RETURN EXACTLY THIS JSON STRUCTURE",
            "Return exactly this structure:",
            "RETURN RAW JSON ONLY.",
        ]
        for heading in headings:
            with self.subTest(heading=heading):
                text = f'Rules first.\n{heading}\n{{"attorneys": []}}'
                self.assertEqual(schema_after_return_heading(text), {"attorneys": []})

    def test_schema_is_found_when_the_return_line_itself_holds_a_brace_that_is_not_json(self):
        # The 2026-11-26 production template: "Start with { and end with }." on the return line.
        text = ('OUTPUT REQUIREMENTS\nReturn RAW JSON ONLY. Start with { and end with }.\n'
                'Return exactly the following keys.\n\n'
                '{\n  "attorneys": [],\n  "expert_fit": null\n}\n\nRULES\nDOCUMENT {{pdf_text}}')
        self.assertEqual(schema_after_return_heading(text), {"attorneys": [], "expert_fit": None})

    def test_text_without_a_return_heading_gives_no_schema(self):
        self.assertIsNone(schema_after_return_heading('Rules about {"attorneys": []} only.'))


class TestEveryExpertPromptMeetsTheRuntimeRequirements(unittest.TestCase):

    def test_every_expert_prompt_meets_the_runtime_requirements(self):
        paths = expert_prompt_paths()
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(prompt=prompt_key(path)):
                self.assert_prompt_meets_the_runtime_requirements(path)

    def assert_prompt_meets_the_runtime_requirements(self, path: str):
        template = read_prompt(path)

        filled, error = build_extract_prompt(template, "COMPLAINT TEXT", 2)
        self.assertIsNone(error, f"{path}: {error}")
        self.assertIn("COMPLAINT TEXT", filled, path)
        self.assertNotIn("{{", filled, f"{path}: a placeholder was left unfilled")
        self.assertNotIn("$json", template, f"{path}: n8n placeholder syntax left in the prompt")

        schema = schema_after_return_heading(template)
        self.assertIsNotNone(schema, f"{path}: no JSON schema after a return heading")
        self.assertIsInstance(schema.get("attorneys"), list, f"{path}: the schema has no attorneys list")

        for key in ATTORNEY_FIELDS:
            self.assertIn(key, template, f"{path}: attorney key {key} is never mentioned")

        extract = {key: f"value of {key}" for key in schema}
        extract["attorneys"] = [{key: f"attorney {key}" for key in ATTORNEY_FIELDS}]
        row = build_output_rows("expert", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)[0]
        written = set(row.values())
        for key in schema:
            if key == "attorneys":
                continue
            self.assertIn(f"value of {key}", written, f"{path}: {key} never reaches the output")
        for key in ATTORNEY_FIELDS:
            self.assertIn(f"attorney {key}", written, f"{path}: attorney {key} never reaches the output")


class TestHouseStyleDeviations(unittest.TestCase):

    def test_house_style_deviations_are_exactly_the_listed_production_quirks(self):
        paths = expert_prompt_paths()
        self.assertTrue(paths)

        actual = {}
        lines = {}
        for path in paths:
            text = read_prompt(path)
            schema = schema_after_return_heading(text)
            self.assertIsNotNone(schema, path)
            lines[path] = {line.strip() for line in text.splitlines() if len(line.strip()) > 20}
            violations = house_style_violations(text, schema)
            if violations:
                actual[prompt_key(path)] = violations

        for first, second in itertools.combinations(paths, 2):
            shared = len(lines[first] & lines[second]) / min(len(lines[first]), len(lines[second]))
            if shared >= NEAR_COPY_RATIO:
                actual.setdefault(prompt_key(first), set()).add("not_a_near_copy")
                actual.setdefault(prompt_key(second), set()).add("not_a_near_copy")

        self.assertEqual(actual, PRODUCTION_DEVIATIONS)


class TestBuildOutputRows(unittest.TestCase):

    def extract(self):
        return {
            "attorneys": [
                {"first_name": "Ana", "last_name": "Ruiz", "email": "ana@firm.com", "phone": None, "address": None,
                 "needs_email_search": False, "search_query": ""},
                {"first_name": "Bo", "last_name": "Li", "email": None, "phone": "555", "address": "1 Main St",
                 "needs_email_search": True, "search_query": "Find Bo Li"},
            ],
            "case_name_short": "Smith v Jones",
            "expert_fit": "strong_fit",
            "confidence_score": 85,
            "outreach_one_liner": "I came across Smith v Jones.",
        }

    def test_one_row_per_attorney(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, self.extract(), None)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["attorney_first_name"], "Ana")
        self.assertEqual(rows[1]["attorney_first_name"], "Bo")
        self.assertEqual(rows[1]["attorney_address"], "1 Main St")

    def test_case_fields_repeat_on_every_attorney_row(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, self.extract(), None)
        for row in rows:
            self.assertEqual(row["case_name_short"], "Smith v Jones")
            self.assertEqual(row["row_index"], 7)
            self.assertEqual(row["expert"], "ariel")

    def test_null_becomes_empty_and_bool_becomes_text(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, self.extract(), None)
        self.assertEqual(rows[1]["attorney_email"], "")
        self.assertEqual(rows[0]["needs_email_search"], "FALSE")
        self.assertEqual(rows[1]["needs_email_search"], "TRUE")
        self.assertEqual(rows[1]["search_query"], "Find Bo Li")

    def test_numbers_are_kept_as_numbers(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, self.extract(), None)
        self.assertEqual(rows[0]["confidence_score"], 85)

    def test_unknown_extract_field_is_still_written(self):
        extract = {**self.extract(), "new_score": "high"}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)
        self.assertEqual(rows[0]["new_score"], "high")

    def test_failed_download_gives_one_row_with_the_error(self):
        pdf = {"text": "", "source": "", "error": "download: 404"}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", pdf, None, None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pdf_downloaded"], "FALSE")
        self.assertEqual(rows[0]["download_error"], "download: 404")
        self.assertEqual(rows[0]["complaint_cell_value"], "https://x.com/a.pdf")
        self.assertEqual(rows[0]["attorney_first_name"], "")

    def test_link_that_is_not_a_pdf_counts_as_not_downloaded(self):
        pdf = {"text": "", "source": "", "error": "strip: no %PDF marker found"}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", pdf, None, None)
        self.assertEqual(rows[0]["pdf_downloaded"], "FALSE")

    def test_failed_extract_gives_one_row_with_the_error(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, None, "llm: timeout")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pdf_downloaded"], "TRUE")
        self.assertEqual(rows[0]["extract_error"], "llm: timeout")

    def test_no_attorneys_still_gives_one_row(self):
        extract = {**self.extract(), "attorneys": []}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["case_name_short"], "Smith v Jones")
        self.assertEqual(rows[0]["attorney_email"], "")

    def test_ocr_source_sets_ocr_used(self):
        pdf = {"text": "body", "source": "ocr", "error": None}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", pdf, self.extract(), None)
        self.assertEqual(rows[0]["ocr_used"], "TRUE")

    def test_email_source_and_check_are_written(self):
        extract = self.extract()
        extract["attorneys"][0]["email_source"] = "document"
        extract["attorneys"][1]["email_source"] = "lookup"
        extract["attorneys"][1]["email_check"] = "generic inbox"
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)
        self.assertEqual(rows[0]["email_source"], "document")
        self.assertEqual(rows[1]["email_source"], "lookup")
        self.assertEqual(rows[1]["email_check"], "generic inbox")

    def test_extract_warning_is_written_next_to_extract_error(self):
        extract = {**self.extract(), "extract_warning": "outreach_one_liner is blank"}
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, extract, None)
        self.assertEqual(rows[0]["extract_warning"], "outreach_one_liner is blank")
        columns = list(rows[0])
        self.assertEqual(columns.index("extract_warning"), columns.index("extract_error") + 1)

    def test_rows_start_with_the_default_column_order(self):
        rows = build_output_rows("ariel", INPUT_ROW, "Complaint Link", PDF_OK, self.extract(), None)
        self.assertEqual(list(rows[0])[:4], ["row_index", "expert", "complaint_cell_value", "pdf_url"])


class TestFormatValue(unittest.TestCase):

    def test_list_becomes_json_text(self):
        self.assertEqual(format_value(["a", "b"]), '["a", "b"]')

    def test_text_is_unchanged(self):
        self.assertEqual(format_value("abc"), "abc")
