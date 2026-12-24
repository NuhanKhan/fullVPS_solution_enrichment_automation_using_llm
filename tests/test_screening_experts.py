import json
import os
import tempfile
import unittest

from enrichment.config import EXPERT_TITLES_PATH, SPECIALTY_GROUPS_PATH
from enrichment.screening_experts import (
    MAX_EXPERTS_SHOWN,
    expert_cell,
    expert_name,
    find_experts,
    has_word,
    load_title_rules,
    recruit_text,
    searchable_title,
)
from enrichment.screening_report import load_groups, specialty_group

RULES = [
    {"needs": ["hydrogeolog", "hydrolog"], "not": [], "titles": ["hydrogeolog", "hydrolog"]},
    {"needs": ["toxicolog"], "not": ["wildlife"], "titles": ["toxicolog"]},
    {"needs": ["fire"], "not": [], "titles": ["fire investig", "fire"]},
]
GROUPS = [{"group": "Hydrogeologist", "words": ["hydrogeolog"]}]


def person(name: str, title: str, retainer: bool = False) -> dict:
    return {"name": name, "title": title, "retainer": retainer}


class TestHasWord(unittest.TestCase):

    def test_a_word_matches_from_its_start_only(self):
        self.assertTrue(has_word("hydrogeolog", "Contaminant Hydrogeologist"))
        self.assertTrue(has_word("fire investig", "Fire / Investigations"))
        self.assertFalse(has_word("lending", "gasoline blending"))
        self.assertFalse(has_word("toxicolog", "aquatic ecotoxicologist"))


class TestExpertName(unittest.TestCase):

    def test_names_as_hubspot_holds_them(self):
        cases = [
            (("Ann", "Lee", "a@example.com"), "Ann Lee"),
            (("Dr. Lee", "Lee", "a@example.com"), "Dr. Lee"),
            (("a@example.com", "a@example.com", "a@example.com"), "a@example.com"),
            ((None, " ", "a@example.com"), "a@example.com"),
            ((" Ann ", None, None), "Ann"),
            ((None, None, None), ""),
        ]
        for parts, expected in cases:
            with self.subTest(parts=parts):
                self.assertEqual(expert_name(*parts), expected)

    def test_a_last_name_inside_a_longer_word_is_kept(self):
        self.assertEqual(expert_name("Leeann", "Lee", None), "Leeann Lee")


class TestSearchableTitle(unittest.TestCase):

    def test_title_specialty_and_prompt_keys_are_all_searched(self):
        text = searchable_title("President", "Human Factors", ["ann_lee_aviation"])

        for word in ("president", "human factors", "aviation"):
            self.assertTrue(has_word(word, text), word)

    def test_missing_parts_are_left_out(self):
        self.assertEqual(searchable_title(None, None, []), "")


class TestFindExperts(unittest.TestCase):

    def test_an_expert_with_the_right_title_is_found(self):
        people = [person("Ann", "Certified Professional Hydrologist"), person("Bob", "Toxicology")]

        self.assertEqual(find_experts("Contaminant hydrogeologist", RULES, people), ["Ann"])

    def test_nobody_is_found_without_a_rule_or_without_a_title(self):
        people = [person("Ann", "Toxicology")]

        self.assertEqual(find_experts("Archaeologist", RULES, people), [])
        self.assertEqual(find_experts("Hydrogeologist", RULES, people), [])

    def test_a_word_that_changes_the_meaning_switches_the_rule_off(self):
        people = [person("Ann", "Toxicology")]

        self.assertEqual(find_experts("Medical toxicologist", RULES, people), ["Ann"])
        self.assertEqual(find_experts("Toxicologist (wildlife)", RULES, people), [])

    def test_either_specialty_of_a_case_that_takes_two_is_enough(self):
        people = [person("Tox", "Toxicology"), person("Hyd", "Hydrologist")]

        self.assertEqual(find_experts("Toxicologist or hydrogeologist", RULES, people), ["Hyd", "Tox"])

    def test_retainers_come_first_then_the_closest_title_then_the_name(self):
        people = [person("Zed", "Fire"), person("Cal", "Fire"), person("Moe", "Fire investigations"),
                  person("Ray", "Fire", retainer=True)]

        self.assertEqual(find_experts("Fire investigator", RULES, people), ["Ray", "Moe", "Cal", "Zed"])

    def test_one_person_under_two_contacts_is_named_once(self):
        people = [person("Zoe", "Fire"), person("Bob", "Fire"), person("Zoe", "Fire investigations")]

        self.assertEqual(find_experts("Fire investigator", RULES, people), ["Zoe", "Bob"])


class TestExpertCell(unittest.TestCase):

    def staff(self, people):
        return {"rules": RULES, "groups": GROUPS, "experts": people}

    def test_at_most_three_names_are_shown(self):
        people = [person(name, "Fire") for name in ("A", "B", "C", "D")]

        self.assertEqual(MAX_EXPERTS_SHOWN, 3)
        self.assertEqual(expert_cell("Fire investigator", self.staff(people)), "A; B; C")

    def test_no_expert_is_a_recruit_flag_with_the_shared_specialty_name(self):
        self.assertEqual(expert_cell("Contaminant hydrogeologist with PFAS experience", self.staff([])),
                         "RECRUIT: HYDROGEOLOGIST")

    def test_specialty_without_a_group_is_recruited_under_its_own_name(self):
        self.assertEqual(expert_cell("Timber  appraisal", self.staff([])), "RECRUIT: TIMBER APPRAISAL")

    def test_recruit_text_is_upper_case(self):
        self.assertEqual(recruit_text("Hydrogeologist"), "RECRUIT: HYDROGEOLOGIST")


class TestRulesFile(unittest.TestCase):

    def test_unreadable_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "rules.json")
            self.assertTrue(load_title_rules(path)[1].startswith("read: "))
            with open(path, "w", encoding="utf-8") as f:
                f.write("{")
            self.assertTrue(load_title_rules(path)[1].startswith("read: "))
            with open(path, "w", encoding="utf-8") as f:
                json.dump(RULES, f)
            self.assertEqual(load_title_rules(path), (RULES, None))

    def test_shipped_rules_have_words_in_plain_form(self):
        rules, error = load_title_rules(EXPERT_TITLES_PATH)

        self.assertIsNone(error)
        for rule in rules:
            self.assertEqual(set(rule), {"needs", "not", "titles"})
            self.assertTrue(rule["needs"] and rule["titles"], rule)
            for word in rule["needs"] + rule["not"] + rule["titles"]:
                self.assertRegex(word, r"^[a-z0-9]+( [a-z0-9]+)*$")

    def test_shipped_rules_on_specialties_the_screening_asked_for(self):
        rules, _error = load_title_rules(EXPERT_TITLES_PATH)
        people = [person("Hydro", "Certified Professional Hydrologist (P.H.) Licensed Geologist"),
                  person("Water", "Water & Wastewater Expert Civil Engineer"), person("Civil", "Civil Engineer"),
                  person("Tox", "Toxicology"), person("Occ", "Occupational medicine"),
                  person("Fire", "Fire Investigations"), person("Auto", "Auto Appraisals"),
                  person("Econ", "Economist"), person("Safety", "OSHA Compliance, Workplace Safety"),
                  person("Traffic", "Traffic engineering")]
        cases = {
            "Contaminant hydrogeologist": ["Hydro"],
            "Environmental engineer specializing in industrial stormwater and NPDES compliance": ["Water"],
            "Hydrogeologist with acid mine drainage experience": ["Hydro"],
            "Civil engineering - drainage and pipe failure": ["Civil", "Water"],
            "Medical toxicologist": ["Tox"],
            "Medical toxicology / occupational and environmental medicine": ["Tox", "Occ"],
            "Ecotoxicologist / environmental toxicologist (wildlife toxicology)": [],
            "Wildfire origin and cause investigator (fire investigator)": ["Fire"],
            "Forest ecologist with expertise in fire/logging effects": [],
            "Air quality scientist with prescribed fire smoke dispersion experience": [],
            "Environmental engineer specializing in air quality and odor dispersion modeling": [],
            "Real estate appraiser with environmental nuisance or stigma expertise": [],
            "Financial economist (securities fraud loss causation and damages)": [],
            "Fisheries economist / economic damages expert": ["Econ"],
            "Industrial hygienist / exposure scientist": [],
            "Transportation planner or traffic engineer with CEQA VMT analysis experience": ["Traffic"],
        }
        for specialty, expected in cases.items():
            with self.subTest(specialty=specialty):
                self.assertEqual(find_experts(specialty, rules, people), expected)


class TestEnvironmentalGroups(unittest.TestCase):

    def test_a_recruit_flag_names_the_specialty_the_case_needs(self):
        groups, _error = load_groups(SPECIALTY_GROUPS_PATH, "environmental_contamination")
        cases = {
            "Wildlife biologist/ecologist with greater sage-grouse expertise": "Wildlife biologist or ecologist",
            "Marine mammal entanglement biologist": "Wildlife biologist or ecologist",
            "Fisheries stock assessment scientist (red snapper population dynamics)": "Wildlife biologist or ecologist",
            "Fisheries economist / economic damages expert": "Damages economist",
            "Marine navigation specialist (vessel operations and bridge clearance)": "Maritime expert",
            "Petroleum refining engineer with gasoline blending experience": "Petroleum engineer",
            "Environmental compliance specialist with dental amalgam/mercury waste management expertise":
                "Environmental engineer or scientist",
            "Air quality/environmental engineer with Clean Air Act permitting expertise": "Air quality engineer",
            "Automotive emissions control engineer (diesel engine calibration)": "Automotive engineer",
            "Environmental remediation cost estimator / remediation engineer": "Environmental remediation cost specialist",
            "Environmental engineer or hydrogeologist specializing in petroleum releases": "Hydrogeologist",
            "Ecotoxicologist / environmental toxicologist (wildlife toxicology)": "Ecotoxicologist",
            "Medical toxicologist with PFAS exposure experience": "Toxicologist",
            "Environmental forensic chemist / analytical chemist": "Chemist or chemical engineer",
            "Asbestos laboratory quality assurance / analytical chemistry (bulk asbestos microscopy)":
                "Industrial hygienist or exposure scientist",
            "Coastal engineer / sediment transport specialist": "Coastal engineer",
            "Agricultural engineering - animal facility ventilation and ammonia control": "Agricultural engineer",
            "Marine oil spill fate and transport / chemical oceanography": "Oceanographer (oil spill fate and transport)",
            "Environmental remediation specialist (with marine/waterway cleanup experience)":
                "Environmental engineer or scientist",
            "Environmental remediation / ecological restoration specialist": "Environmental engineer or scientist",
            "Architectural historian / historic preservation specialist": "Historic preservation specialist",
            "Historical archaeologist / historic preservation specialist": "Archaeologist",
            "Transportation planner specializing in vehicle-miles-traveled (VMT) analysis": "Traffic engineer",
            "Industrial hygienist / indoor air exposure scientist": "Industrial hygienist or exposure scientist",
        }
        for specialty, expected in cases.items():
            with self.subTest(specialty=specialty):
                self.assertEqual(specialty_group(specialty, groups), expected)


if __name__ == "__main__":
    unittest.main()
