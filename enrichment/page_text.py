"""Is the text layer of one PDF page real text, or only stamps, a few words or garbled letters?"""

import re

from enrichment.config import MIN_CHARS_PER_REAL_PAGE, MIN_COMMON_WORD_SHARE

WORD = re.compile(r"[a-z]+")

# Words every page of an English complaint is full of. A layer with wrongly mapped letters, or
# without spaces between the words, has almost none of them.
COMMON_WORDS = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "by", "defendant", "for", "from", "in", "is", "it",
    "not", "of", "on", "or", "plaintiff", "that", "the", "this", "to", "was", "which", "with",
))


def is_real_page(page: str) -> bool:
    """True when the page holds enough visible characters and its words are plain English.

    Only visible characters count: a scan can carry a filing stamp padded with hundreds of spaces.
    """

    words = page.split()
    visible_chars = len("".join(words))
    if visible_chars < MIN_CHARS_PER_REAL_PAGE:
        return False

    common = 0
    for word in WORD.findall(page.lower()):
        if word in COMMON_WORDS:
            common += 1
    return common / len(words) >= MIN_COMMON_WORD_SHARE
