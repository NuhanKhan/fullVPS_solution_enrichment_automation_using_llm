"""The HubSpot experts as matchmaker profiles. Pure.

Measured on 2026-12-24 with 419 complaints that the experts' own prompts had judged, at the cut-off
of 0.5: a title with the bio finds 97% of the strong fits, our written profiles 96% on the same
experts, and a title alone 79% over all experts.
"""

ABOUT_MAX_CHARS = 900


def pool_profiles(experts: list[dict], written: dict) -> tuple[dict, list[str]]:
    """One profile per usable expert: (profiles, names of the experts without a prompt).

    An expert with a prompt keeps the written profile under the prompt key. Everybody else is known
    by name and described by the HubSpot title and bio. A second contact of the same person, and a
    contact without a title, is left out.
    """

    profiles = {}
    seen = set()
    for expert in experts:
        if not expert["prompts"]:
            continue
        seen.add(expert["name"])
        for key in expert["prompts"]:
            if key in written:
                profiles[key] = written[key]

    from_reading = []
    for expert in experts:
        name = expert["name"]
        if not name or not expert["title"] or name in seen:
            continue
        seen.add(name)
        about = " ".join((expert["about"] or "").split())[:ABOUT_MAX_CHARS]
        profiles[name] = {"specialty": expert["title"], "about": about}
        from_reading.append(name)
    return profiles, from_reading
