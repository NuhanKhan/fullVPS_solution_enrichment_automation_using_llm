"""The three columns of a case none of our experts suits: a short case name and the expert it needs. Pure.

The client puts the lawyers of such cases in one general campaign, and the values stand inside the
sentences of its emails: "... looking for an environmental engineer in Roe v. Acme".
"""

import re

from enrichment.config import MATCH_FROM_READING, SCREENED_EXPERTS_KEY
from enrichment.format_output import SPEC_COLUMNS
from enrichment.not_fit import NOT_FIT_VALUES, row_error, verdict_of
from enrichment.screening_text import plain, specialty_group

# A profession ends in one of these. Without one the name is a field, such as "pattern design".
PROFESSION_ENDINGS = (
    "ologist", "iatrist", "economist", "geneticist", "hygienist", "scientist", "specialist", "statistician",
    "chemist", "therapist", "pharmacist", "acupuncturist", "arborist", "archivist", "reconstructionist", "strategist",
    "dentist", "orthodontist", "prosthodontist", "linguist", "physicist", "toxicologist", "ician",
    "expert", "analyst", "consultant", "accountant", "actuary", "attorney", "lawyer", "litigator",
    "engineer", "examiner", "appraiser", "planner", "estimator", "surveyor", "investigator", "designer",
    "developer", "inspector", "auditor", "adjuster", "architect", "surgeon", "nurse", "midwife",
    "veterinarian", "historian", "professional", "practitioner", "administrator", "educator", "programmer",
    "broker", "underwriter", "banker", "trader", "pilot", "psychologist", "counselor", "curator", "chef", "conservator",
    "illustrator", "librarian", "interpreter", "translator", "researcher", "professor",
)
AFTER_COMMA = re.compile(r"\s*[,;].*$")
AFTER_DASH = re.compile(r"\s*:\s.*$|\s+[-\u2013\u2014]\s.*$")
AFTER_PROFESSION = re.compile(r"\s*,?\s+(?:with|specializing|specialized|experienced|practicing|focused on)\s.*$")
BRACKETS = re.compile(r"\s*\([^)]*\)?")
PROPER_FIRST_WORDS = (
    "american", "brazilian", "chinese", "european", "medicaid", "medicare", "superfund",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware", "florida",
    "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "ohio", "oklahoma", "oregon", "pennsylvania", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "wisconsin", "wyoming",
)
# The start of a name only when the next word has a capital too: New York, Bank Secrecy Act
FIRST_WORDS_OF_NAMES = ("bank", "new", "north", "renewable", "south", "west")
SMALL_WORDS = ("a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to")
WORDS_WITHOUT_MEANING = ("and", "or", "of", "expert", "specialist", "analyst", "examiner", "practices", "other")
# Said as a word, not letter by letter
SPOKEN_ACRONYMS = ("hipaa", "nasa", "fema", "rico", "saas", "lidar", "stem", "medicare", "fasb", "nafta")
LETTERS_WITH_AN = "aefhilmnorsx"

SMALL_VERSUS = re.compile(r"\s+(?:v|vs|versus)\b\.?\s+")
ANY_VERSUS = re.compile(SMALL_VERSUS.pattern, re.IGNORECASE)
MORE_PARTIES = re.compile(
    r"\s*,?\s+(?:et\.?\s*al\b.*|individually\b.*|(?:and\s+)?on behalf of\b.*|(?:f/)?(?:d/b/a|dba)\b.*|plaintiffs?$|defendants?$)", re.IGNORECASE)
NAME_ENDING = re.compile(r"^(?:jr|sr|ii|iii|iv|m\.?d|ph\.?d|d\.?o|esq)\b\.?", re.IGNORECASE)
COMPANY_ENDING = re.compile(
    r"(?<!&)(?<!\band)\s+(?:inc|incorporated|l\.?l\.?c|l\.?l\.?p|l\.?p|ltd|limited|corp|corporation|co|company|"
    r"p\.?l\.?l\.?c|p\.?c|p\.?a|n\.?a)\.?$", re.IGNORECASE)


def is_profession(name: str) -> bool:
    text = name.lower()
    return text.endswith(PROFESSION_ENDINGS) or re.split(r"\s+(?:in|of|for)\s", text)[0].endswith(PROFESSION_ENDINGS)


def has_own_capitals(word: str) -> bool:
    """True for IP, OB/GYN, DoD, mRNA, 3D or K-12: capitals that are not just a first letter."""

    for part in re.split(r"[/-]", word):
        letters = re.sub(r"[^A-Za-z]", "", part)
        if any(letter.isupper() for letter in letters[1:]):
            return True
        if letters.isupper() and re.search(r"\d", word):
            return True
    return False


def lower_words(name: str) -> str:
    """The name as it stands inside a sentence: lower case, but for acronyms and names."""

    words = name.split()
    capitals = []
    for word in words[1:]:
        if not has_own_capitals(word) and word.lower() not in SMALL_WORDS:
            capitals.append(word[0].isupper())
    title_case = bool(capitals) and all(capitals)
    name_in_front = words[0].lower() in PROPER_FIRST_WORDS
    if len(words) > 1 and words[0].lower() in FIRST_WORDS_OF_NAMES and not title_case:
        name_in_front = words[1][0].isupper()
    parts = []
    for index, word in enumerate(words):
        lower = not has_own_capitals(word) and (title_case or index == 0)
        if index == 0 and name_in_front:
            lower = False
        parts.append(word.lower() if lower else word)
    return " ".join(parts)


def spec_specialty(name: str | None) -> str:
    """One profession for the middle of a sentence, without its article: "structural engineer"."""

    alternatives = []
    for part in BRACKETS.sub("", str(name or "")).split(" / "):
        text = AFTER_PROFESSION.sub("", AFTER_DASH.sub("", " ".join(part.split()))).strip()
        if not is_profession(text):
            text = AFTER_COMMA.sub("", text)
        if text:
            alternatives.append(text)
    for text in alternatives:
        if is_profession(text):
            return lower_words(text)
    if not alternatives:
        return ""
    return f"expert in {lower_words(alternatives[0])}"


def starts_with_vowel_sound(name: str) -> bool:
    first = re.split(r"[\s/-]", name)[0]
    letters = re.sub(r"[^A-Za-z]", "", first)
    if not letters or first[0].isdigit():
        return first.startswith("8")
    if letters.lower() in SPOKEN_ACRONYMS:
        return letters[0].lower() in "aeio"
    if has_own_capitals(first) or len(letters) == 1:
        return letters[0].lower() in LETTERS_WITH_AN
    word = letters.lower()
    if word.startswith(("hour", "honest", "heir")):
        return True
    if word.startswith(("uni", "use", "usa", "usu", "uti", "uro", "ura", "eu", "one")) and not word.startswith("unin"):
        return False
    return word[0] in "aeiou"


def with_article(name: str) -> str:
    if not name:
        return ""
    if starts_with_vowel_sound(name):
        return f"an {name}"
    return f"a {name}"


def short_party(text: str) -> str:
    """The first party of one side, without its company ending."""

    chunks = [chunk.strip() for chunk in MORE_PARTIES.sub("", text.strip()).split(",")]
    party = chunks[0]
    if len(chunks) > 1 and NAME_ENDING.match(chunks[1]):
        party += f", {chunks[1]}"
    party = MORE_PARTIES.sub("", party)
    while COMPANY_ENDING.search(party):
        party = COMPANY_ENDING.sub("", party)
    return party


def split_sides(text: str) -> list[str]:
    """The two sides of a case name, or the whole name in one piece.

    The small v comes first, because a capital one is usually a middle initial: Ravi V. Poe v Acme.
    """

    if SMALL_VERSUS.search(text):
        return SMALL_VERSUS.split(text, maxsplit=1)
    return ANY_VERSUS.split(text, maxsplit=1)


def short_case_name(name: str) -> str:
    """A sheet's case name as "First Party v. First Party"; a name without two sides is kept."""

    text = " ".join(name.split())
    if text.isupper():
        text = re.sub(r"[A-Za-z]+(?:'[A-Za-z]+)*", lambda word: capitalized(word.group()), text)
    sides = split_sides(text)
    if len(sides) != 2:
        return text
    return f"{short_party(sides[0]) or sides[0]} v. {short_party(sides[1]) or sides[1]}"


def capitalized(word: str) -> str:
    """O'NEIL'S as O'Neil's: a part after an apostrophe only gets a capital behind a single letter."""

    parts = word.lower().split("'")
    for index, part in enumerate(parts):
        if index == 0 or len(parts[index - 1]) == 1:
            parts[index] = part.capitalize()
    return "'".join(parts)


def spec_case_name(read_name: str | None, sheet_name: str | None) -> str:
    """The reader's short name with "v.", or the sheet's name shortened when there is none."""

    text = " ".join(str(read_name or "").split())
    if text:
        return " v. ".join(split_sides(text))
    return short_case_name(str(sheet_name or ""))


def spec_values(specialty: str, read_name: str | None, sheet_name: str | None) -> dict:
    return {
        "case_name_spec": spec_case_name(read_name, sheet_name),
        "expert_specialty_spec": with_article(specialty),
        "expert_specialty_spec_no_article": specialty,
    }


def shared_words(name: str, group: str) -> float:
    """How many of the shared name's own words the name has, from 0 to 1, by their first five letters."""

    wanted = {word[:5] for word in plain(group).split() if word not in WORDS_WITHOUT_MEANING}
    if not wanted:
        return 0.0
    return len(wanted & {word[:5] for word in plain(name).split()}) / len(wanted)


def specialty_name(name: str, groups: list[dict]) -> str:
    """The specialty of one case as an email can use it.

    The shared names were made for counting, so some are wrong for the single case: a chiropractor is
    counted under medical billing. A profession of its own is therefore kept. The shared name replaces
    a field ("forensic accounting") or names joined by a slash when it means the same, and professions
    joined by "and" or "or" only when all of it is in the name.
    """

    own = spec_specialty(name)
    group = specialty_group(name, groups)
    shared = 0.0
    if "(other" not in group:
        shared = shared_words(name, group)
    joined = re.search(r"\s(?:and|or)\s", own) is not None and " or " not in group
    unclear = "/" in AFTER_PROFESSION.sub("", name) or own.startswith("expert in ")
    if (unclear and shared >= 0.5) or (joined and shared == 1):
        return spec_specialty(group)
    return own


def screened_specialty(result: dict, groups: list[dict]) -> str:
    """The expert a screened case needs first."""

    for role in ("primary_expert", "secondary_expert"):
        needed = result.get(role)
        if needed:
            return specialty_name(needed["specialty"], groups)
    return ""


def add_blank_spec_columns(output_rows: list[dict]) -> None:
    """Every row of a new run has the three columns, so every output file has the same ones."""

    for output_row in output_rows:
        for column in SPEC_COLUMNS:
            output_row.setdefault(column, "")


def uncovered_and_answered(row: dict, output_rows: list[dict]) -> bool:
    """True for a screened case whose specialty no job title of ours covers, once every expert answered.

    It belongs in the general campaign even beside a match (user, 2027-01-02): the expert matched is
    often from a neighbouring field, a trademark attorney on a case that needs a chemist.
    """

    if row.get(SCREENED_EXPERTS_KEY) != []:
        return False
    for output_row in output_rows:
        if row_error(output_row):
            return False
    return True


def no_suitable_expert(output_rows: list[dict], prompts_by_expert: dict) -> bool:
    """True when every expert asked about a case is out, so it belongs in the general campaign.

    An expert with a prompt is out when the prompt says no. One known only by job title has nobody
    checking the match, so only a strong match counts: in the client's first upload to that campaign
    (2026-12-31) 1,394 of 1,480 cases had a possible match and none a strong one. A failed expert
    leaves the case open until a retry.
    """

    for output_row in output_rows:
        if row_error(output_row):
            return False
        expert = output_row.get("expert") or ""
        if not expert:
            continue
        prompts = prompts_by_expert.get(expert) or {}
        if expert in MATCH_FROM_READING or prompts.get("from_reading"):
            if output_row.get("match_fit") == "strong_fit":
                return False
        elif verdict_of(output_row, {expert: prompts.get("lookup_rule") or {}, "default": {}}) not in NOT_FIT_VALUES:
            return False
    return True
