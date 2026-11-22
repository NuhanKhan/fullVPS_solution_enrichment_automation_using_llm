# Two addresses count as the same firm when their lower-case letters and digits match this far
ADDRESS_KEY_LENGTH = 30


def is_blank(value: object) -> bool:
    if value is None:
        return True
    return str(value).strip() == ""


def address_key(address: object) -> str:
    """Lower-case letters and digits only, first 30, so the same firm's address notes still match."""

    if address is None:
        return ""
    text = str(address).strip().lower()
    letters_and_digits = "".join(char for char in text if char.isalnum())
    return letters_and_digits[:ADDRESS_KEY_LENGTH]


def first_value(attorneys: list[dict], indexes: list[int], field: str) -> str:
    """The first non-blank value of one contact field among these attorneys, or ""."""

    for index in indexes:
        value = attorneys[index].get(field)
        if not is_blank(value):
            return str(value).strip()
    return ""


def fill_contact(attorney: dict, phone: str, address: str) -> None:
    """Copy a known phone and address into the blank slots of one attorney."""

    if is_blank(attorney.get("phone")) and phone:
        attorney["phone"] = phone
    if is_blank(attorney.get("address")) and address:
        attorney["address"] = address


def share_firm_contacts(attorneys: list[dict]) -> list[dict]:
    """Share a phone and address between attorneys at the same firm inside one complaint.

    Returns new dicts, never changes the input.
    """

    shared = [dict(attorney) for attorney in attorneys]

    groups = {}
    for index, attorney in enumerate(shared):
        key = address_key(attorney.get("address"))
        if key:
            groups.setdefault(key, []).append(index)

    firm_contacts = {}
    for key, indexes in groups.items():
        phone = first_value(shared, indexes, "phone")
        address = first_value(shared, indexes, "address")
        firm_contacts[key] = (phone, address)
        for index in indexes:
            fill_contact(shared[index], phone, address)

    # One firm on the whole complaint: attorneys with no address at all work there too
    if len(firm_contacts) == 1:
        phone, address = next(iter(firm_contacts.values()))
        for attorney in shared:
            if not address_key(attorney.get("address")):
                fill_contact(attorney, phone, address)

    return shared


def fill_from_complaint(attorneys: list[dict]) -> list[dict]:
    """Give every attorney still missing a contact the first phone / first address of the complaint.

    This is the last resort n8n uses, after the same-firm sharing. Returns new dicts.
    """

    filled = [dict(attorney) for attorney in attorneys]
    indexes = list(range(len(filled)))
    phone = first_value(filled, indexes, "phone")
    address = first_value(filled, indexes, "address")

    for attorney in filled:
        fill_contact(attorney, phone, address)

    return filled
