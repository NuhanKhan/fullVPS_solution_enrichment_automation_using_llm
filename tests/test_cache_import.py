import unittest

from enrichment.cache_import import entry_from_cache_file

FAKE_EXTRACT = {"attorneys": [], "expert_fit": "not_fit"}


def full_entry(**overrides) -> dict:
    entry = {
        "url": "https://example.com/a.pdf",
        "expert": "expert-a",
        "prompt_version": "abc123",
        "source": "native",
        "cost": 0.25,
        "email_lookup": True,
        "extract": FAKE_EXTRACT,
    }
    entry.update(overrides)
    return entry


class TestEntryFromCacheFile(unittest.TestCase):

    def test_entry_with_all_fields_maps_to_a_row(self):
        row, error = entry_from_cache_file(full_entry())

        self.assertIsNone(error)
        self.assertEqual(row, full_entry())

    def test_old_entry_without_cost_gets_zero_cost(self):
        entry = full_entry()
        del entry["cost"]

        row, error = entry_from_cache_file(entry)

        self.assertIsNone(error)
        self.assertEqual(row["cost"], 0.0)

    def test_old_entry_without_email_lookup_counts_as_looked_up(self):
        entry = full_entry()
        del entry["email_lookup"]

        row, error = entry_from_cache_file(entry)

        self.assertIsNone(error)
        self.assertTrue(row["email_lookup"])

    def test_old_entry_without_prompt_version_is_none(self):
        entry = full_entry()
        del entry["prompt_version"]

        row, error = entry_from_cache_file(entry)

        self.assertIsNone(error)
        self.assertIsNone(row["prompt_version"])

    def test_entry_without_url_or_expert_is_an_error(self):
        for field in ("url", "expert"):
            with self.subTest(field=field):
                entry = full_entry()
                del entry[field]

                row, error = entry_from_cache_file(entry)

                self.assertIsNone(row)
                self.assertTrue(error.startswith("parse: "))

    def test_url_surrounding_spaces_are_stripped(self):
        row, error = entry_from_cache_file(full_entry(url=" https://example.com/a.pdf "))

        self.assertIsNone(error)
        self.assertEqual(row["url"], "https://example.com/a.pdf")
