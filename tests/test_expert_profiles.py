import unittest
from pathlib import Path

from enrichment.expert_profiles import (
    GROUPS,
    MAX_SPECIALTY_WORDS,
    load_profiles,
    validate_profiles,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILES_PATH = REPO_ROOT / "prompts" / "expert_profiles.json"
EXPERTS_DIR = REPO_ROOT / "prompts" / "experts"


def profile(**overrides) -> dict:
    entry = {
        "specialty": "A short specialty",
        "group": "engineering",
        "accepts": ["first phrase", "second phrase", "third phrase"],
        "rejects": ["something that is not a fit"],
        "draft": True,
    }
    entry.update(overrides)
    return entry


class TestProfilesFile(unittest.TestCase):

    def test_every_expert_prompt_has_a_profile_and_no_extra(self):
        profiles, error = load_profiles(PROFILES_PATH)

        self.assertIsNone(error)
        prompt_keys = {path.stem for path in EXPERTS_DIR.glob("*.txt")}
        self.assertEqual(set(profiles), prompt_keys)


class TestValidateProfiles(unittest.TestCase):

    def test_profile_with_missing_key_is_an_error_naming_it(self):
        bad = {"expert-a": profile()}
        del bad["expert-a"]["group"]

        profiles, error = validate_profiles(bad)

        self.assertIsNone(profiles)
        self.assertIn("expert-a", error)
        self.assertIn("group", error)

    def test_unknown_group_is_an_error(self):
        profiles, error = validate_profiles({"expert-a": profile(group="not-a-group")})

        self.assertIsNone(profiles)
        self.assertIn("expert-a", error)
        self.assertIn("not-a-group", error)

    def test_profile_lists_have_the_allowed_length(self):
        too_few = {"expert-a": profile(accepts=["only one", "only two"])}
        too_many = {"expert-a": profile(accepts=[f"phrase {n}" for n in range(13)])}
        too_many_rejects = {"expert-a": profile(rejects=[f"reject {n}" for n in range(13)])}

        for name, profiles in (
            ("too few accepts", too_few),
            ("too many accepts", too_many),
            ("too many rejects", too_many_rejects),
        ):
            with self.subTest(name=name):
                validated, error = validate_profiles(profiles)
                self.assertIsNone(validated)
                self.assertIn("expert-a", error)

    def test_specialty_has_at_most_12_words(self):
        words = [f"word{n}" for n in range(MAX_SPECIALTY_WORDS)]
        allowed, error = validate_profiles({"expert-a": profile(specialty=" ".join(words))})
        self.assertIsNone(error)
        self.assertIsNotNone(allowed)

        too_long = {"expert-a": profile(specialty=" ".join(words + ["extra"]))}
        validated, error = validate_profiles(too_long)

        self.assertIsNone(validated)
        self.assertIn("expert-a", error)
        self.assertIn("specialty", error)

    def test_every_known_group_is_accepted(self):
        for group in GROUPS:
            with self.subTest(group=group):
                validated, error = validate_profiles({"expert-a": profile(group=group)})
                self.assertIsNone(error)
                self.assertIsNotNone(validated)


if __name__ == "__main__":
    unittest.main()
