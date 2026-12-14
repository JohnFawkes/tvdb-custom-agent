"""Title normalisation and match scoring."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Iterable

_YEAR_SUFFIX = re.compile(r"\s*[(\[]\s*(\d{4})\s*[)\]]\s*$")
_NON_WORD = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+")
_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+")
# Japanese honorifics, which titles write with a hyphen ("Hanaori-san") and folder names often without.
_HONORIFIC = re.compile(r"\b(\w+) (san|kun|chan|sama|senpai|sensei|dono)\b", re.IGNORECASE)
# "Tracker (2024)" at the start of a folder or file name.
_LEADING_YEAR = re.compile(r"^(.*?)\s*[(\[]\s*((?:19|20)\d{2})\s*[)\]]")
_PATH_SEP = re.compile(r"[\\/]")

# An alias is weaker evidence than a show's own name or translated name, so a show
# that is only *also known as* the title loses a tie to the show of that name.
ALIAS_WEIGHT = 0.95


def split_year(title: str) -> tuple[str, int | None]:
    """``"Doctor Who (2005)"`` -> ``("Doctor Who", 2005)``."""
    m = _YEAR_SUFFIX.search(title)
    if not m:
        return title.strip(), None
    return title[: m.start()].strip(), int(m.group(1))


def year_from_path(path: str | None, title: str) -> int | None:
    """The year in a folder or file name that starts with ``title``:
    ``"TV/Tracker (2024)/Season 01/…"`` -> 2024 for "Tracker"."""
    want = normalize(split_year(title)[0])
    if not path or not want:
        return None
    for part in _PATH_SEP.split(path):
        m = _LEADING_YEAR.match(part)
        if m and normalize(m.group(1)) == want:
            return int(m.group(2))
    return None


def normalize(title: str | None) -> str:
    if not title:
        return ""
    text = unicodedata.normalize("NFKD", title)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = _NON_WORD.sub(" ", text)
    text = _SPACES.sub(" ", text).strip()
    text = _LEADING_ARTICLE.sub("", text)
    return text


def title_similarity(query: str, candidates: Iterable[str]) -> float:
    """Best similarity (0..1) between ``query`` and any candidate title."""
    q = normalize(query)
    if not q:
        return 0.0
    best = 0.0
    for cand in candidates:
        c = normalize(cand)
        if not c:
            continue
        if c == q:
            return 1.0
        ratio = SequenceMatcher(None, q, c).ratio()
        # A candidate that merely appends a year/country ("Shameless US").
        if c.startswith(q + " ") or q.startswith(c + " "):
            ratio = max(ratio, 0.9)
        best = max(best, ratio)
    return best


def query_variants(title: str) -> list[str]:
    """Other searches to try when TVDB finds nothing for ``title``.

    TVDB's search only returns titles that contain every word of the query, so a long
    title whose wording differs from TVDB's by a single word finds nothing. Try the
    title with Japanese honorifics hyphenated ("Hanaori-san"), then each half of a long
    title on its own. Results are still scored against the whole title.
    """
    title = _SPACES.sub(" ", title).strip()
    seen = {title.lower()}
    variants: list[str] = []

    def add(query: str) -> None:
        query = query.strip()
        if len(normalize(query)) >= 3 and query.lower() not in seen:
            seen.add(query.lower())
            variants.append(query)

    add(_HONORIFIC.sub(r"\1-\2", title))
    words = title.split(" ")
    if len(words) >= 4:
        half = (len(words) + 1) // 2
        add(" ".join(words[:half]))
        add(" ".join(words[half:]))
    return variants


def score(
    query: str,
    year: int | None,
    candidates: Iterable[str],
    cand_year: int | None,
    rank: int = 0,
    aliases: Iterable[str] = (),
) -> int:
    """Return a 0..100 confidence score. ``candidates`` are the show's own and
    translated names; ``aliases`` count slightly less."""
    sim = max(title_similarity(query, candidates), ALIAS_WEIGHT * title_similarity(query, aliases))
    points = sim * 85.0
    if year and cand_year:
        diff = abs(year - cand_year)
        if diff == 0:
            points += 15
        elif diff == 1:
            points += 7
        else:
            points -= min(30, diff * 5)
    elif not year:
        points += 5  # no year to compare: don't punish
    points -= min(rank, 10) * 0.5  # TVDB's own relevance as a tie breaker
    return max(0, min(100, int(round(points))))


def year_of(value: object) -> int | None:
    if value is None:
        return None
    m = re.match(r"^\s*(\d{4})", str(value))
    return int(m.group(1)) if m else None
