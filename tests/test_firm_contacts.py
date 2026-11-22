import unittest

from enrichment.firm_contacts import fill_from_complaint, share_firm_contacts


def attorney(first="Ana", last="Ruiz", phone=None, address=None, email=None):
    return {"first_name": first, "last_name": last, "email": email, "phone": phone, "address": address}


class TestShareFirmContacts(unittest.TestCase):

    def test_attorneys_at_the_same_address_share_phone(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street, Suite 200", phone="555-1000"),
            attorney(first="Bo", address="1 main street suite 200", phone=""),
        ]
        result = share_firm_contacts(attorneys)
        self.assertEqual(result[0]["phone"], "555-1000")
        self.assertEqual(result[1]["phone"], "555-1000")

    def test_attorney_without_address_gets_the_single_firm_contact(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street", phone="555-1000"),
            attorney(first="Bo", address=None, phone=None),
        ]
        result = share_firm_contacts(attorneys)
        self.assertEqual(result[1]["phone"], "555-1000")
        self.assertEqual(result[1]["address"], "1 Main Street")

    def test_two_different_firms_do_not_share_contacts(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street", phone="555-1000"),
            attorney(first="Bo", address="9 Oak Avenue", phone=None),
            attorney(first="Cy", address=None, phone=None),
        ]
        result = share_firm_contacts(attorneys)
        self.assertIsNone(result[1]["phone"])
        self.assertIsNone(result[2]["phone"])
        self.assertIsNone(result[2]["address"])

    def test_existing_contacts_are_not_overwritten(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street", phone="555-1000"),
            attorney(first="Bo", address="1 Main Street", phone="555-2000"),
        ]
        result = share_firm_contacts(attorneys)
        self.assertEqual(result[0]["phone"], "555-1000")
        self.assertEqual(result[1]["phone"], "555-2000")

    def test_addresses_that_differ_after_thirty_characters_are_the_same_firm(self):
        # The n8n rule compares only the first 30 letters and digits of the address
        attorneys = [
            attorney(first="Ana", address="1 Main Street, Suite 200, Building Number 100", phone="555-1000"),
            attorney(first="Bo", address="1 Main Street, Suite 200, Building Number 101", phone=None),
        ]
        result = share_firm_contacts(attorneys)
        self.assertEqual(result[1]["phone"], "555-1000")


class TestFillFromComplaint(unittest.TestCase):

    def test_remaining_gaps_are_filled_from_the_complaint(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street", phone="555-1000"),
            attorney(first="Bo", address="9 Oak Avenue", phone=None),
            attorney(first="Cy", address=None, phone=None),
        ]
        result = fill_from_complaint(attorneys)
        self.assertEqual(result[1]["phone"], "555-1000")
        self.assertEqual(result[1]["address"], "9 Oak Avenue")
        self.assertEqual(result[2]["phone"], "555-1000")
        self.assertEqual(result[2]["address"], "1 Main Street")

    def test_nothing_is_filled_when_no_attorney_has_a_contact(self):
        attorneys = [attorney(first="Ana"), attorney(first="Bo")]
        result = fill_from_complaint(attorneys)
        self.assertIsNone(result[0]["phone"])
        self.assertIsNone(result[1]["address"])

    def test_empty_list_is_handled(self):
        self.assertEqual(fill_from_complaint([]), [])
        self.assertEqual(share_firm_contacts([]), [])


class TestInputIsNotModified(unittest.TestCase):

    def test_input_attorneys_are_not_modified(self):
        attorneys = [
            attorney(first="Ana", address="1 Main Street", phone="555-1000"),
            attorney(first="Bo", address="1 main street", phone=None),
        ]
        original = [dict(item) for item in attorneys]
        shared = share_firm_contacts(attorneys)
        filled = fill_from_complaint(attorneys)
        self.assertEqual(attorneys, original)
        self.assertIsNot(shared[1], attorneys[1])
        self.assertIsNot(filled[1], attorneys[1])
