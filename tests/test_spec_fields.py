import unittest

from enrichment.format_output import SPEC_COLUMNS
from enrichment.spec_fields import (
    add_blank_spec_columns,
    no_suitable_expert,
    screened_specialty,
    short_case_name,
    spec_case_name,
    spec_specialty,
    spec_values,
    with_article,
)


class TestSpecialty(unittest.TestCase):
    def check(self, pairs: dict) -> None:
        for name, wanted in pairs.items():
            with self.subTest(name=name):
                self.assertEqual(spec_specialty(name), wanted)

    def test_a_shared_name_is_written_in_lower_case(self):
        self.check({
            "Structural engineer": "structural engineer",
            "Wage-and-hour damages analyst": "wage-and-hour damages analyst",
            "Neurologist or neurosurgeon": "neurologist or neurosurgeon",
        })

    def test_acronyms_and_names_keep_their_capitals(self):
        self.check({
            "IP damages economist": "IP damages economist",
            "AI training data expert": "AI training data expert",
            "Board-certified OB/GYN or gynecologic surgeon": "board-certified OB/GYN or gynecologic surgeon",
            "mRNA vaccine formulation scientist": "mRNA vaccine formulation scientist",
            "Federal contracts and DoD procurement specialist": "federal contracts and DoD procurement specialist",
            "Former New York liquor licensing consultant": "former New York liquor licensing consultant",
        })

    def test_a_name_in_title_case_is_lower_case_too(self):
        self.check({"Molecular Biology Expert": "molecular biology expert",
                    "Payroll And Overtime Damages Analyst": "payroll and overtime damages analyst"})

    def test_a_list_before_the_profession_is_kept_whole(self):
        self.check({"Music, film and media expert": "music, film and media expert",
                    "Audio, video and image forensics examiner": "audio, video and image forensics examiner"})

    def test_hyphens_and_slashes_are_no_acronyms(self):
        self.check({"Obstetrician-Gynecologist": "obstetrician-gynecologist",
                    "Video/Digital Media Forensics Examiner": "video/digital media forensics examiner",
                    "OB-GYN physician": "OB-GYN physician",
                    "Life-sciences M&A transaction specialist": "life-sciences M&A transaction specialist"})

    def test_a_place_or_program_name_keeps_its_capital_in_front(self):
        self.check({"Bank Secrecy Act compliance": "expert in Bank Secrecy Act compliance",
                    "New product launch analyst": "new product launch analyst",
                    "New York liquor licensing law": "expert in New York liquor licensing law",
                    "Delaware real estate attorney": "Delaware real estate attorney",
                    "California family law practitioner": "California family law practitioner",
                    "Medicare Advantage coding and compliance": "expert in Medicare Advantage coding and compliance",
                    "Brazilian customs compliance": "expert in Brazilian customs compliance"})

    def test_brackets_and_everything_after_the_profession_are_left_out(self):
        self.check({
            "Physiatrist (physical medicine and rehabilitation)": "physiatrist",
            "Cardiologist with Marfan syndrome experience": "cardiologist",
            "Molecular biologist specializing in fetal DNA analysis": "molecular biologist",
            "Life insurance actuary, with product experience": "life insurance actuary",
            "Standard-of-care expert: a Texas attorney": "standard-of-care expert",
            "Forensic accounting \u2014 fraudulent transfer": "expert in forensic accounting",
            "Forensic accounting \u2013 fund accounting": "expert in forensic accounting",
            "Construction defect engineering focused on shower pans": "expert in construction defect engineering",
            "Painting conservator specializing in mold": "painting conservator",
        })

    def test_of_several_names_the_first_profession_is_used(self):
        self.check({
            "Pain medicine / pain management physician": "pain management physician",
            "Industrial engineer / time-and-motion specialist": "industrial engineer",
            "AML/BSA compliance expert": "AML/BSA compliance expert",
        })

    def test_a_field_without_a_profession_becomes_an_expert_in_it(self):
        self.check({
            "Textile and surface pattern design": "expert in textile and surface pattern design",
            "Web tracking / ad-tech privacy forensics": "expert in web tracking",
            "Obstetrics and gynecology, with subspecialty in maternal medicine": "expert in obstetrics and gynecology",
        })

    def test_an_expert_in_something_stays_as_it_is(self):
        self.check({"UX expert in dark patterns": "UX expert in dark patterns",
                    "Certificate of occupancy compliance expert": "certificate of occupancy compliance expert"})

    def test_no_name_gives_nothing(self):
        for name in (None, "", "  "):
            self.assertEqual(spec_specialty(name), "")


class TestArticle(unittest.TestCase):
    def test_the_article_follows_the_sound(self):
        pairs = {
            "structural engineer": "a structural engineer",
            "environmental engineer": "an environmental engineer",
            "IP damages economist": "an IP damages economist",
            "FDA regulatory expert": "an FDA regulatory expert",
            "HVAC engineer": "an HVAC engineer",
            "UX expert": "a UX expert",
            "U.K. tax specialist": "a U.K. tax specialist",
            "HIPAA compliance expert": "a HIPAA compliance expert",
            "ERISA fee expert": "an ERISA fee expert",
            "SEC disclosure expert": "an SEC disclosure expert",
            "K-12 school safety expert": "a K-12 school safety expert",
            "mRNA vaccine scientist": "an mRNA vaccine scientist",
            "user experience expert": "a user experience expert",
            "urologist": "a urologist",
            "underground utility expert": "an underground utility expert",
            "university administrator": "a university administrator",
            "hourly pay analyst": "an hourly pay analyst",
            "3D geological illustrator": "a 3D geological illustrator",
        }
        for name, wanted in pairs.items():
            with self.subTest(name=name):
                self.assertEqual(with_article(name), wanted)

    def test_nothing_gets_no_article(self):
        self.assertEqual(with_article(""), "")


class TestCaseName(unittest.TestCase):
    def test_the_readers_name_only_gets_the_point_after_the_v(self):
        pairs = {
            "Jane Roe v City of Springfield": "Jane Roe v. City of Springfield",
            "Jane Roe v. Acme": "Jane Roe v. Acme",
            "Jane Roe vs Acme": "Jane Roe v. Acme",
            "Evers & Company, CPA's v Cheri's Books": "Evers & Company, CPA's v. Cheri's Books",
            " Jane  Roe V Acme ": "Jane Roe v. Acme",
            "In re Acme Data Breach": "In re Acme Data Breach",
        }
        for name, wanted in pairs.items():
            with self.subTest(name=name):
                self.assertEqual(spec_case_name(name, "Other v. Name"), wanted)

    def test_a_middle_initial_is_not_the_versus(self):
        pairs = {
            "Ravi V. Poe v Acme": "Ravi V. Poe v. Acme",
            "Ana V Poe vs. Lou V. Roe": "Ana V Poe v. Lou V. Roe",
            "Roe v Hill V Alley Sports": "Roe v. Hill V Alley Sports",
            "Acme d/b/a Paper v Love vs. Design": "Acme d/b/a Paper v. Love vs. Design",
        }
        for name, wanted in pairs.items():
            with self.subTest(name=name):
                self.assertEqual(spec_case_name(name, None), wanted)
        self.assertEqual(spec_case_name(None, "Ravi V. Poe v. Acme Tools, Inc."), "Ravi V. Poe v. Acme Tools")

    def test_without_a_readers_name_the_sheets_name_is_shortened(self):
        for blank in (None, "", "  "):
            self.assertEqual(spec_case_name(blank, "Roe v. Acme Tools, Inc."), "Roe v. Acme Tools")
        self.assertEqual(spec_case_name(None, None), "")

    def test_company_endings_and_further_parties_are_left_out(self):
        pairs = {
            "Roe v. Acme Tools, LLC,,": "Roe v. Acme Tools",
            "Acme Tools Llc v. Ic Goods Llc": "Acme Tools v. Ic Goods",
            "Roe v. Acme Meat Co., Inc.": "Roe v. Acme Meat",
            "Roe v. Smith & Co.": "Roe v. Smith & Co.",
            "First Bank v. Other Trust Co., Larry Doe, Karen Poe et al": "First Bank v. Other Trust",
            "Roe et al. v. Acme Corporation et al": "Roe v. Acme",
            "Jin Roe, individually and on behalf of others v. Acme": "Jin Roe v. Acme",
            "Larry Roe, Jr. v. S & C Tools Company": "Larry Roe, Jr. v. S & C Tools",
            "Roe v. Acme Tools LLC d/b/a Acme Shop": "Roe v. Acme Tools",
            "Roe v. Acme LLC F/d/b/a Old Shop LLC D/B/A Shop": "Roe v. Acme",
            "Roe v. Acme Clinic Dba Shop": "Roe v. Acme Clinic",
            "Tam Roe Plaintiff v. Win Poe MD, Defendant": "Tam Roe v. Win Poe MD",
        }
        for name, wanted in pairs.items():
            with self.subTest(name=name):
                self.assertEqual(short_case_name(name), wanted)

    def test_a_name_in_capitals_is_written_normally(self):
        self.assertEqual(short_case_name("JOHN ROE V. ACME TOOLS, INC."), "John Roe v. Acme Tools")
        self.assertEqual(short_case_name("JOHN ROE V. O'NEIL'S DINER"), "John Roe v. O'Neil's Diner")

    def test_a_name_without_two_sides_is_kept(self):
        self.assertEqual(short_case_name("In re Acme Data Breach"), "In re Acme Data Breach")
        self.assertEqual(short_case_name("LLC v. Inc."), "LLC v. Inc.")


GROUPS = [
    {"group": "Wage-and-hour damages analyst", "words": ["payroll", "wage and hour"]},
    {"group": "Digital forensics examiner", "words": ["digital forensic", "computer forensic"]},
    {"group": "Forensic accountant", "words": ["forensic account"]},
    {"group": "Insurance claims-handling expert", "words": ["insurance", "underwriting"]},
    {"group": "Medical billing and coding expert", "words": ["utilization review"]},
    {"group": "Psychiatrist or psychologist", "words": ["psychiatr"]},
    {"group": "Fire origin and cause investigator", "words": ["fire"]},
    {"group": "Physician (other specialty)", "words": ["cardiolog"]},
]


class TestScreenedSpecialty(unittest.TestCase):

    def needed(self, name: str | None) -> dict | None:
        return None if name is None else {"specialty": name}

    def check(self, primary: str | None, secondary: str | None, wanted: str) -> None:
        result = {"primary_expert": self.needed(primary), "secondary_expert": self.needed(secondary)}
        with self.subTest(primary=primary):
            self.assertEqual(screened_specialty(result, GROUPS), wanted)

    def test_a_profession_of_its_own_is_kept(self):
        self.check("Geriatric psychiatrist with capacity experience", "Chemist", "geriatric psychiatrist")
        self.check("Digital forensics examiner specializing in phones", None, "digital forensics examiner")
        self.check("Chemist", None, "chemist")
        self.check("Psychiatrist and sleep medicine physician", None, "psychiatrist and sleep medicine physician")

    def test_a_field_or_a_pair_of_names_takes_the_shared_name(self):
        self.check("Forensic accounting", None, "forensic accountant")
        self.check("Payroll/wage-and-hour damages analyst", None, "wage-and-hour damages analyst")
        self.check("Payroll reconstruction / wage-and-hour damages analyst", None, "wage-and-hour damages analyst")
        self.check("Payroll and wage-and-hour damages analyst", None, "wage-and-hour damages analyst")
        self.check("Fire cause investigation", None, "fire origin and cause investigator")
        self.check("Digital forensics / computer forensics", None, "digital forensics examiner")

    def test_a_shared_name_that_means_something_else_is_not_used(self):
        self.check("Consumer/commercial credit underwriting expert", None, "consumer/commercial credit underwriting expert")
        self.check("Insurance and lending practices expert", None, "insurance and lending practices expert")
        self.check("Life insurance underwriting", None, "expert in life insurance underwriting")
        self.check("Chiropractic utilization review", None, "expert in chiropractic utilization review")

    def test_the_second_expert_when_there_is_no_first(self):
        self.check(None, "Chemist", "chemist")

    def test_a_group_of_leftovers_is_no_name(self):
        self.check("Cardiology with Marfan experience", None, "expert in cardiology")
        self.check("Cardiology / heart failure physician", None, "heart failure physician")

    def test_no_expert_gives_nothing(self):
        self.check(None, None, "")


PROMPTS = {
    "ann_doctor": {"lookup_rule": {"field": "expert_fit", "values": ["strong_fit"]}},
    "own_words": {"lookup_rule": {"field": "case_fit", "values": ["qualified"]}},
    "no_label": {"lookup_rule": {"all_named": True}},
    "Tox One": {"from_reading": True, "lookup_rule": {"all_named": True}},
}


class TestNoSuitableExpert(unittest.TestCase):
    def row(self, expert: str, match_fit: str = "", **values) -> dict:
        return {"expert": expert, "match_fit": match_fit, "extract_error": "", "download_error": "", **values}

    def check(self, wanted: bool, *rows: dict) -> None:
        self.assertIs(no_suitable_expert(list(rows), PROMPTS), wanted)

    def test_nobody_is_no_suitable_expert(self):
        self.check(True, self.row(""))

    def test_an_expert_known_by_title_only_suits_when_the_match_is_strong(self):
        self.check(True, self.row("Tox One", "possible_fit"))
        self.check(False, self.row("Tox One", "strong_fit"))

    def test_an_expert_with_a_prompt_suits_unless_the_prompt_says_no(self):
        self.check(False, self.row("ann_doctor", "possible_fit", expert_fit="possible_fit"))
        self.check(True, self.row("ann_doctor", "strong_fit", expert_fit="not_fit"))
        self.check(True, self.row("own_words", "strong_fit", case_fit="Not_Qualified", expert_fit="strong_fit"))
        self.check(False, self.row("own_words", "possible_fit", case_fit="requires_manual_review"))
        self.check(False, self.row("no_label", "possible_fit"))

    def test_one_suitable_expert_is_enough(self):
        self.check(False, self.row("Tox One", "possible_fit"), self.row("ann_doctor", expert_fit="strong_fit"))

    def test_a_failed_expert_leaves_the_case_open(self):
        self.check(False, self.row("Tox One", "possible_fit"), self.row("ann_doctor", extract_error="llm: x"))
        self.check(False, self.row("", download_error="ocr: x"))

    def test_medilex_is_judged_by_the_match_like_the_others_written_from_the_reading(self):
        prompts = {"medilex_medical": {"lookup_rule": {"all_named": True}}}
        self.assertTrue(no_suitable_expert([self.row("medilex_medical", "possible_fit")], prompts))
        self.assertFalse(no_suitable_expert([self.row("medilex_medical", "strong_fit")], prompts))


class TestValues(unittest.TestCase):
    def test_the_three_columns(self):
        self.assertEqual(spec_values("structural engineer", "Roe v Acme", "ignored"), {
            "case_name_spec": "Roe v. Acme",
            "expert_specialty_spec": "a structural engineer",
            "expert_specialty_spec_no_article": "structural engineer",
        })
        self.assertEqual(tuple(spec_values("x", "a v b", None)), SPEC_COLUMNS)

    def test_blank_columns_never_write_over_a_value(self):
        rows = [{"a": 1}, {"case_name_spec": "Roe v. Acme"}]
        add_blank_spec_columns(rows)
        self.assertEqual(rows[0], {"a": 1, **dict.fromkeys(SPEC_COLUMNS, "")})
        self.assertEqual(rows[1]["case_name_spec"], "Roe v. Acme")
        self.assertEqual(rows[1]["expert_specialty_spec"], "")


if __name__ == "__main__":
    unittest.main()
