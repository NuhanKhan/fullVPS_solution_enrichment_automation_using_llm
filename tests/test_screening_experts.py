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

    def test_a_title_with_a_word_of_not_titles_is_passed_over(self):
        rules = [{"needs": ["structural"], "not": [], "titles": ["forensic engineer"],
                  "not_titles": ["medical device"]}]
        people = [person("Ann", "Forensic Engineer"), person("Bob", "Forensic Engineer, Medical Device Failure")]

        self.assertEqual(find_experts("Structural engineer", rules, people), ["Ann"])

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
            self.assertEqual(set(rule) - {"not_titles"}, {"needs", "not", "titles"})
            self.assertTrue(rule["needs"] and rule["titles"], rule)
            for word in rule["needs"] + rule["not"] + rule["titles"] + rule.get("not_titles", []):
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

    def test_shipped_rules_on_property_consumer_insurance_and_estate_specialties(self):
        rules, _error = load_title_rules(EXPERT_TITLES_PATH)
        people = [person("Struct", "Forensic Engineer"), person("Device", "Principal Forensic Engineer, Medical Device"),
                  person("Water", "Water & Wastewater Expert Civil Engineer"), person("Civil", "Civil Engineer"),
                  person("Build", "Construction | a_b_construction_defects"),
                  person("Arch", "Architecture and Construction Defects"), person("Land", "Landscape architecture"),
                  person("Mech", "Mechanical Engineer"), person("Metal", "Metallurgy and engineer"),
                  person("Bone", "President- Materials Science | c_d_metallurgy"),
                  person("Chem", "Corporate Scientist/Consultant"), person("Brand", "Trademark | e_f_trademark"),
                  person("Econ", "Economist"), person("IpEcon", "Economics IP Damages"),
                  person("Soft", "AI + Software"), person("Ins", "Insurance and Risk Management"),
                  person("Law", "Legal Malpractice"), person("Mind", "Forensic Psychiatry"),
                  person("Test", "Neuropsychology and Forensic Psychology"), person("Survey", "Land Surveyor"),
                  person("Safe", "OSHA Compliance, Workplace Safety"), person("Appr", "Certified General Real Estate Appraiser"),
                  person("Auto", "Auto Appraisal (mechanical, fire, cause and origin)"),
                  person("Blaze", "Fire Investigations"), person("Onco", "Hematology Oncology"),
                  person("Manage", "Property Management"), person("Data", "Digital Forensics"),
                  person("Work", "LCP + Vocational"), person("Skin", "Wound Care"), person("Knee", "Orthopedic Surgery"), person("Heart", "Cardiologist"), person("Drug", "Pharmacology"),
                  person("Crash", "Accident Reconstruction"), person("Teeth", "Dentist"), person("Lift", "Crane operations")]
        cases = {
            "Forensic structural engineer": ["Struct"],
            "Forensic geotechnical engineering": ["Civil", "Struct"],
            "Forensic building envelope engineer": ["Struct", "Arch", "Build"],
            "Forensic roofing/water-intrusion engineer": ["Struct", "Arch", "Build"],
            "Construction cost estimator / quantity surveyor": ["Build"],
            "Construction scheduling/delay analyst": ["Build"],
            "Environmental remediation cost estimator / remediation engineer": [],
            "Forensic plumbing engineer / plumbing failure investigator": ["Mech"],
            "Forensic appliance failure analyst with corrosion/materials expertise": ["Mech", "Metal"],
            "Forensic metallurgist": ["Metal"],
            "Polymer/materials scientist with expertise in compostability of consumer products": ["Chem", "Metal"],
            "Consumer survey / advertising perception expert": ["Brand"],
            "Trademark likelihood-of-confusion survey expert": ["Brand"],
            "Digital advertising click fraud forensics": [],
            "Forensic economist / trademark damages expert": ["Econ", "IpEcon"],
            "Economic damages / reasonable royalty expert": ["IpEcon", "Econ"],
            "Antitrust economist (industrial organization and econometrics)": [],
            "Software forensics and code comparison": ["Soft"],
            "Insurance claims handling / bad faith claims practices": ["Ins"],
            "Legal malpractice / estate planning attorney": ["Law"],
            "Geriatric psychiatrist or neuropsychologist with retrospective capacity assessment experience":
                ["Mind", "Test"],
            "Land surveyor (boundary/easement surveyor)": ["Survey"],
            "Construction site safety / OSHA compliance expert": ["Safe"],
            "Real estate appraisal (eminent domain/condemnation valuation)": ["Appr"],
            "Personal property appraiser specializing in firearms": [],
            "Dental equipment damage/valuation specialist": [],
            "Veterinary cardiology": [],
            "Pharmacologist / toxicologist with opioid pharmacology expertise": ["Drug"],
            "Aviation accident reconstruction engineer": [],
            "Periodontist or oral medicine specialist": ["Teeth"],
            "Forensic crane and rigging engineer": ["Lift"],
            "Forensic accountant": [],
            "Industrial hygienist / mold assessment specialist": [],
            "Naval architecture / marine engineering": [],
            "Forensic electrical engineer": [],
            "Telecommunications network engineer / broadband network architecture expert": [],
            "Display hardware engineer with experience in LED backlight architectures": [],
            "Antitrust economist with health care/dental provider market experience": [],
            "Textile testing / woven fabric construction expert": [],
            "Automotive forensic engineering - sunroof/water intrusion": [],
            "Welding/hot-work fire safety expert": ["Safe", "Blaze"],
            "Forensic fire cause and origin investigator": ["Blaze"],
            "Vehicle fire cause and origin investigator": ["Auto", "Blaze"],
            "Fire and explosion origin and cause investigation": ["Blaze"],
            "Fire sprinkler systems engineer": ["Blaze"],
            "Oncology clinical trial biostatistician": [],
            "Industrial hygienist / mold and habitability assessor": [],
            "Recycling systems / multi-material packaging specialist": [],
            "Forensic engineer specializing in building water-loss causation": ["Struct"],
            "Fine art conservator specializing in water damage to original artworks": [],
            "Water damage restoration estimator": [],
            "Certified industrial hygienist / water-damage microbial growth": [],
            "Mechanical / plumbing (MEP) engineer": ["Mech"],
            "Vinyl plank flooring installation expert": ["Build"],
            "Residential kitchen cabinetry/casework installation expert": ["Build"],
            "Insurance agency/producer standard of care": ["Ins"],
            "Email forensics / email authentication specialist": ["Data"],
            "Wildfire origin and cause investigation": ["Blaze"],
            "Vocational rehabilitation / occupational analysis": ["Work"],
            "Wound care / pressure injury specialist (physician)": ["Skin"],
            "Orthopedic surgeon": ["Knee"],
        }
        for specialty, expected in cases.items():
            with self.subTest(specialty=specialty):
                self.assertEqual(sorted(find_experts(specialty, rules, people)), sorted(expected))

    def test_shipped_rules_on_business_employment_and_ip_specialties(self):
        rules, _error = load_title_rules(EXPERT_TITLES_PATH)
        people = [person("Econ", "Economist"), person("IpEcon", "Economics IP Damages"),
                  person("Law", "Legal Malpractice"), person("Condo", "Real Estate, Condominium and Sports Law Attorney"),
                  person("Broker", "Real Estate / law, brokerage"), person("Loans", "Real Estate - Lending, Mortgages"),
                  person("Data", "Digital Forensics"), person("Soft", "AI + Software"), person("Brand", "Trademark"),
                  person("Home", "Nursing Home and Post Acute-Care Services"),
                  person("Clinic", "Skilled Nursing Facility - Medical Director"),
                  person("Old", "Geriatrician, Internal Medicine"), person("Nurse", "Legal Nurse Consulting and Nurse"),
                  person("Np", "Family Nurse Practitioner, Urgent Care"), person("Hosp", "Hospitalist"),
                  person("Er", "Emergency medicine"), person("Kids", "Emergency Med + Ped EM"),
                  person("Gut", "Gastroenterology"), person("Foot", "Podiatric Foot Surgeon"),
                  person("Vein", "Vascular"), person("Stroke", "Vascular Neurology"), person("Uro", "Urology"),
                  person("Chest", "Cardiothoracic Surgery"), person("Cut", "General Surgery"),
                  person("Lung", "Pulmonary & Critical Care Medicine"), person("Kidney", "Nephrology"),
                  person("Sleep", "Anesthesiology"), person("Scan", "Diagnostic Radiology"), person("Rn", "RN - Home Health, ER, Int Radiology"),
                  person("Ray", "Interventional Radiologist"), person("Beam", "Radiation Oncology"),
                  person("Pt", "Physical Therapy"), person("Chiro", "Chiropractor"),
                  person("Ent", "ENT | laura_van_de_laar_ent"), person("Child", "Pediatric Neurology"),
                  person("Bills", "Medical Billing, Coding, UCR Fees"), person("Truck", "Trucking / CDL /"),
                  person("Cop", "Police Procedures & Use of Force"), person("Jail", "Prison Medicine"),
                  person("Mine", "Mining and Accident Reconstruction"), person("School", "Education & Schools and School Safety"),
                  person("Knee", "Orthopedic Surgery"), person("Skin", "Dermatology"), person("Teeth", "Dentist"),
                  person("Wound", "Wound Care"), person("Onco", "Medical Oncology"), person("Heart", "Cardiologist"),
                  person("Mech", "Mechanical Engineer"), person("Metal", "Metallurgy and engineer"),
                  person("Chem", "Corporate Scientist/Consultant"), person("Arch", "Architect"),
                  person("Build", "Construction | a_b_construction_defects"), person("Lift", "Crane operations"),
                  person("Hotel", "Hotels Expert"), person("Ins", "Insurance and Risk Management"),
                  person("Manage", "Property Management"), person("Fly", "President | kit_darby_aviation"),
                  person("Dog", "Animal Behavior / Dog Bites"), person("Guard", "Campus Safety and Security"),
                  person("Plastic", "Plastic Surgeon"), person("Tox", "Toxicology"), person("Factor", "Human Factors"),
                  person("Drug", "Pharmacology"), person("Bug", "Entomologist, Pest"), person("Work", "LCP + Vocational")]
        cases = {
            "Wage-and-hour payroll reconstruction analyst": ["Econ", "IpEcon"],
            "Payroll/wage-and-hour damages analyst": ["Econ", "IpEcon"],
            "Labor economist (lost earnings and benefits valuation)": ["Econ", "IpEcon"],
            "Labor economist specializing in monopsony power and wage suppression": [],
            "Labor statistician / employment discrimination statistician": [],
            "Payroll/wage-and-hour damages analyst with hospitality tip-pool experience": ["Econ", "IpEcon"],
            "Patent damages economist": ["Econ", "IpEcon"],
            "Accident and health insurance actuarial expert (ancillary benefits pricing)": [],
            "Airline revenue management and pricing systems specialist": [],
            "Cybersecurity and data breach forensics": ["Data"],
            "Cybersecurity incident response and data-breach forensics": ["Data"],
            "Web tracking and privacy forensics": ["Data"],
            "Cybersecurity and information security expert": [],
            "Blockchain forensics / cryptocurrency tracing": [],
            "Digital forensics and cloud security expert": ["Data"],
            "Data privacy and security expert": [],
            "Forensic document examiner (questioned documents)": [],
            "Family law attorney": ["Law"],
            "Estate planning and probate attorney": ["Law"],
            "Patent prosecution attorney": [],
            "New York condominium and real estate development attorney": ["Condo", "Law"],
            "Title examiner / title abstractor": ["Broker"],
            "Antitrust economist with experience in real estate brokerage": [],
            "Forensic accounting - real estate brokerage commission reconstruction": [],
            "Forensic accountant with restaurant/hospitality industry experience": [],
            "Forensic accountant with SaaS/software revenue experience": [],
            "Forensic accountant with mortgage loan originator compensation experience": [],
            "Forensic accountant specializing in construction fraud and bid-rigging": [],
            "Forensic accounting - real estate/property management funds tracing": [],
            "Forensic accounting - healthcare/dental practice revenue": [],
            "Securities/insurance agent supervision compliance": [],
            "Corporate valuation expert (aerospace and satellite industry)": [],
            "Business valuation expert experienced in closely held construction contracting companies": [],
            "Commercial loan workout / credit underwriting": ["Loans"],
            "Long-term care nursing / nursing home standard of care": ["Clinic", "Home", "Nurse", "Rn"],
            "Nursing home administration / long-term care operations": ["Clinic", "Home"],
            "Long-term care / geriatric nursing": ["Clinic", "Home", "Nurse", "Old", "Rn"],
            "Geriatric medicine": ["Old"],
            "Geriatric psychiatrist": [],
            "Skilled nursing facility therapy billing and Medicare reimbursement compliance": ["Bills"],
            "Registered nurse standard of care": ["Nurse", "Rn"],
            "Nurse practitioner standard-of-care expert": ["Np"],
            "Hospitalist / internal medicine": ["Hosp", "Old"],
            "Emergency medicine physician": ["Er", "Kids"],
            "Gastroenterology": ["Gut"],
            "Podiatric surgery / foot and ankle surgery": ["Foot"],
            "Vascular surgery": ["Vein"],
            "Vascular neurology / stroke neurology": ["Stroke"],
            "Urologist": ["Uro"],
            "Pediatric urology": [],
            "Cardiothoracic surgeon": ["Chest"],
            "General surgery / acute care surgery": ["Cut"],
            "Pediatric general surgeon": [],
            "Pulmonary / critical care medicine": ["Lung"],
            "Nephrologist": ["Kidney"],
            "Anesthesiologist": ["Sleep"],
            "Diagnostic radiology": ["Scan"],
            "Interventional radiology": ["Ray"],
            "Physical therapist": ["Pt"],
            "Chiropractic standard of care": ["Chiro"],
            "Otolaryngologist": ["Ent"],
            "Pediatric neurology": ["Child"],
            "Healthcare reimbursement / usual, customary, and reasonable (UCR) rate expert": ["Bills"],
            "Plastic surgery billing and coding expert": ["Bills"],
            "FMCSA motor carrier safety compliance expert": ["Truck"],
            "Freight brokerage and motor carrier vetting": [],
            "Police practices and procedures": ["Cop"],
            "Correctional medicine": ["Jail"],
            "Coal reserve geology / mining engineering": ["Mine"],
            "Cryptocurrency mining operations": [],
            "K-12 school administration and child abuse reporting": ["School"],
            "Orthopedic/spinal implant device engineering": [],
            "Biomedical engineer specializing in dermatological devices": [],
            "Dental radiography alignment systems engineer": [],
            "Wound-care biomedical engineering": [],
            "Pharmaceutical formulation scientist with oncology drug experience": [],
            "Oncology clinical trial design": [],
            "Clinical trial expert in ophthalmology drug development": [],
            "Veterinary surgical oncologist": [],
            "Veterinary pharmacology / pharmacovigilance for canine arthritis": [],
            "Mechanical engineer specializing in firearm trigger mechanisms": [],
            "Mechanical engineering with consumer product design": ["Mech"],
            "Geriatric medicine (post-fall fracture causation)": ["Old"],
            "MRAM/semiconductor device physics, magnetic tunnel junction architecture": [],
            "Franchise data architecture analyst": [],
            "Residential architect / architectural plan comparison": ["Arch"],
            "Power electronics engineer specializing in converter packaging": [],
            "Stage rigging and chain hoist automation engineer": [],
            "Gene therapy safety / AAV vector toxicology": [],
            "FDA regulatory consultant with human factors engineering experience": [],
            "Digital forensics examiner (mobile devices and audio data flows)": ["Data"],
            "Construction cost estimator / construction damages consultant": ["Build"],
            "Interventional radiologist with implantable vascular access device experience": ["Ray"],
            "Business valuation expert (closely held assisted-living entities)": [],
            "Managed long-term care health plan operations": [],
            "Healthcare practice management valuation, with physical therapy practice experience": [],
            "Legal malpractice standard-of-care expert (attorney) with nursing board defense experience": ["Law"],
        }
        for specialty, expected in cases.items():
            with self.subTest(specialty=specialty):
                self.assertEqual(sorted(find_experts(specialty, rules, people)), sorted(expected))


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




class TestPropertyConsumerInsuranceAndEstateGroups(unittest.TestCase):

    def test_a_recruit_flag_names_the_specialty_the_case_needs(self):
        cases = {
            "Food science / nutrition labeling expert": "Food scientist",
            "Food analytical chemist / edible oil authentication specialist": "Chemist or chemical engineer",
            "Forensic engineer specializing in building water-loss causation": "Mechanical or plumbing engineer",
            "Financial economist (loss causation and damages)": "Securities and financial economist",
            "Personal property appraiser specializing in firearms": "Personal property appraiser",
            "Fine art conservator specializing in water damage to original artworks": "Personal property appraiser",
            "Forensic electrical engineer with utility wildfire ignition experience": "Electrical engineer",
            "Fire cause and origin investigator": "Fire origin and cause investigator",
            "Gas distribution/pipeline safety engineer": "Underground utility and pipeline safety expert",
            "Pediatric Allergist/Immunologist": "Allergist or immunologist",
            "Neonatology with expertise in necrotizing enterocolitis": "Neonatologist",
            "Forensic meteorology": "Forensic meteorologist",
            "Projector photometry / optical metrology": "Display and photometry engineer",
            "User experience / human-computer interaction expert": "User experience expert",
            "Recycling systems / materials recovery engineering": "Recycling systems expert",
            "Water damage restoration estimator": "Construction cost and restoration estimator",
        }
        for category in ("consumer_claims", "construction_property", "estates_family", "insurance_property_loss"):
            groups, _error = load_groups(SPECIALTY_GROUPS_PATH, category)
            for specialty, expected in cases.items():
                with self.subTest(category=category, specialty=specialty):
                    self.assertEqual(specialty_group(specialty, groups), expected)


class TestBusinessAndIpGroups(unittest.TestCase):

    def test_a_recruit_flag_names_the_specialty_the_case_needs(self):
        cases = {
            "Semiconductor memory design engineer specializing in 3D-stacked DRAM": "Electronics and semiconductor engineer",
            "Power electronics engineer (DC/DC converter design)": "Electronics and semiconductor engineer",
            "Wireless communications/RF systems engineer": "Wireless and telecommunications engineer",
            "Telecommunications/telephony systems engineering": "Wireless and telecommunications engineer",
            "Video codec engineer with AV1 expertise": "Audio and video systems engineer",
            "Audio signal processing / spatial audio engineer": "Audio and video systems engineer",
            "Forensic video/audio examiner": "Audio, video and image forensics examiner",
            "Digital image / multimedia forensics analyst": "Audio, video and image forensics examiner",
            "Forensic musicologist": "Music, film and media expert",
            "Blockchain forensics / cryptocurrency tracing": "Blockchain forensics analyst",
            "Apparel brand authentication / counterfeit detection": "Product authentication and counterfeit expert",
            "AI/ML training data provenance and forensics": "AI training data expert",
            "Freight brokerage / logistics industry expert": "Freight and logistics expert",
            "Airline revenue management and pricing systems specialist": "Airline industry expert",
            "Clinical trial biostatistician": "Clinical trial expert",
            "FDA regulatory affairs / biopharmaceutical manufacturing": "FDA regulatory expert",
            "Veterinary neurologist": "Veterinarian",
            "Art appraiser specializing in contemporary art": "Art and collectibles appraiser",
            "Investment banking / M&A advisory process expert": "Investment banking expert",
            "Antitrust economist with airline market experience": "Antitrust economist",
            "Forensic accountant with cryptocurrency and blockchain tracing experience": "Forensic accountant",
            "Forensic accountant": "Forensic accountant",
            "Securities economist / financial economist": "Securities and financial economist",
            "Mechanical engineer specializing in firearm trigger mechanisms": "Firearms expert",
        }
        for category in ("financial_regulatory", "commercial_professional_liability", "ip_digital_evidence"):
            groups, _error = load_groups(SPECIALTY_GROUPS_PATH, category)
            for specialty, expected in cases.items():
                with self.subTest(category=category, specialty=specialty):
                    self.assertEqual(specialty_group(specialty, groups), expected)


if __name__ == "__main__":
    unittest.main()
