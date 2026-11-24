"""The extract a match-run row gets from the neutral reading, without an expert prompt."""

from enrichment.firm_contacts import fill_from_complaint, share_firm_contacts


def claims_text(claims: object) -> str:
    """The reading's claims as one nature_of_suit cell. Non-text and blank entries are left out."""

    if not isinstance(claims, list):
        return ""
    parts = []
    for claim in claims:
        if not isinstance(claim, str):
            continue
        text = claim.strip()
        if text:
            parts.append(text)
    return "; ".join(parts)


def extract_from_reading(reading: dict) -> dict:
    """The reading's attorneys and case fields in the shape the row builder takes.

    The attorneys are copied, then a phone and address are shared inside a firm and filled from the
    complaint, so the reading passed in is never changed. There is no expert_fit, no confidence_score
    and no one-liner: the user decided these rows carry no outreach line, and it is not a warning.
    """

    attorneys = share_firm_contacts(reading.get("attorneys") or [])
    attorneys = fill_from_complaint(attorneys)
    return {
        "attorneys": attorneys,
        "plaintiff_firm": reading.get("plaintiff_firm"),
        "case_name_short": reading.get("case_name_short"),
        "summary": reading.get("summary"),
        "claim_amount": reading.get("claim_amount"),
        "nature_of_suit": claims_text(reading.get("claims")),
        "outreach_one_liner": "",
    }
