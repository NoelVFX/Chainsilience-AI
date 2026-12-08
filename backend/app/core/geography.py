"""Country resolution that understands how news actually refers to places.

Headlines say "Canadian lumber", "Ottawa", "US tariffs" or "Chinese exports"
far more often than the formal country name. Matching only the exact word
"Canada" (or dropping "US" to avoid the pronoun) therefore loses most relevant
stories. This module maps each country to its demonym and major cities/capital,
and handles the ambiguous "US" acronym case-sensitively (the country is written
"US", the pronoun "us"). Shared by event country-detection and the relevance
geo signal.
"""
from __future__ import annotations

import re

# Canonical country -> lowercase surface forms (demonym, capital / major cities,
# safe variants). Matched case-insensitively. Order carries no meaning:
# resolve_country weighs where and how each country is mentioned.
_ALIASES: dict[str, tuple[str, ...]] = {
    "Taiwan": ("taiwanese", "taipei", "kaohsiung", "hsinchu"),
    "China": ("chinese", "beijing", "shanghai", "shenzhen", "guangdong", "prc"),
    "Japan": ("japanese", "tokyo", "osaka", "nagoya", "yokohama"),
    "USA": ("american", "u.s.", "u.s.a.", "usa", "united states", "washington"),
    "Vietnam": ("vietnamese", "hanoi", "ho chi minh"),
    "Malaysia": ("malaysian", "kuala lumpur", "penang"),
    "Korea": ("korean", "south korea", "south korean", "seoul"),
    "India": ("indian", "mumbai", "delhi", "chennai", "bengaluru"),
    "Germany": ("german", "berlin", "munich", "hamburg"),
    "Netherlands": ("dutch", "amsterdam", "rotterdam"),
    "France": ("french", "paris"),
    "Italy": ("italian", "rome", "milan"),
    "Spain": ("spanish", "madrid", "barcelona"),
    "Poland": ("polish", "warsaw"),
    "Mexico": ("mexican", "mexico city"),
    "Brazil": ("brazilian", "sao paulo", "brasilia"),
    "Canada": ("canadian", "ottawa", "toronto", "vancouver", "montreal"),
    "UK": ("british", "britain", "u.k.", "uk", "united kingdom", "london", "england"),
    "Philippines": ("filipino", "philippine", "manila"),
    "Indonesia": ("indonesian", "jakarta"),
    "Thailand": ("thai", "bangkok"),
    "Turkey": ("turkish", "ankara", "istanbul"),
    "Singapore": ("singaporean",),
    "Australia": ("australian", "sydney", "melbourne"),
    "Bangladesh": ("bangladeshi", "dhaka"),
    "Ukraine": ("ukrainian", "kyiv", "kiev"),
    "Russia": ("russian", "moscow"),
    "Iran": ("iranian", "tehran"),
    "Israel": ("israeli", "tel aviv", "jerusalem"),
    "Iraq": ("iraqi", "baghdad"),
    "Yemen": ("yemeni", "houthi", "red sea"),
    "Egypt": ("egyptian", "cairo", "suez"),
    "Saudi Arabia": ("saudi", "riyadh"),
    "UAE": ("emirati", "dubai", "abu dhabi", "united arab emirates"),
    "Chile": ("chilean", "santiago", "antofagasta", "valparaiso", "atacama"),
    "Peru": ("peruvian", "lima", "callao"),
    "Argentina": ("argentine", "argentinian", "buenos aires"),
    "Colombia": ("colombian", "bogota", "medellin"),
    "Panama": ("panamanian", "panama canal"),
    "Pakistan": ("pakistani", "karachi", "lahore", "islamabad"),
    "Sri Lanka": ("sri lankan", "colombo"),
    "Myanmar": ("burmese", "yangon"),
    "Cambodia": ("cambodian", "phnom penh"),
    "Hong Kong": ("hongkonger",),
    "Kazakhstan": ("kazakh", "astana", "almaty"),
    "Nigeria": ("nigerian", "lagos", "abuja"),
    "South Africa": ("south african", "johannesburg", "durban", "cape town"),
    "Morocco": ("moroccan", "casablanca", "tangier"),
    "DR Congo": ("congolese", "kinshasa", "democratic republic of the congo", "drc"),
    "Belgium": ("belgian", "brussels", "antwerp"),
    "Switzerland": ("swiss", "zurich", "geneva"),
    "Sweden": ("swedish", "stockholm", "gothenburg"),
    "Czech Republic": ("czech", "czechia", "prague"),
    "Hungary": ("hungarian", "budapest"),
    "Ireland": ("irish", "dublin"),
    "Austria": ("austrian", "vienna"),
    "Norway": ("norwegian", "oslo"),
    "Finland": ("finnish", "helsinki"),
    "New Zealand": ("new zealander", "auckland", "wellington"),
    "Qatar": ("qatari", "doha"),
}

# Normalise the common spellings a user might type (or a feed might use) to our
# canonical key, so "US" / "USA" / "United States" all resolve to one country.
_CANON = {
    "us": "USA",
    "u.s.": "USA",
    "u.s.a.": "USA",
    "united states": "USA",
    "america": "USA",
    "uk": "UK",
    "u.k.": "UK",
    "united kingdom": "UK",
    "britain": "UK",
    "great britain": "UK",
    "south korea": "Korea",
    "republic of korea": "Korea",
    "united arab emirates": "UAE",
    "republic of china": "Taiwan",
    "roc": "Taiwan",
    "people's republic of china": "China",
    "peoples republic of china": "China",
    "mainland china": "China",
    "korea, republic of": "Korea",
    "the netherlands": "Netherlands",
    "holland": "Netherlands",
    "czechia": "Czech Republic",
    "türkiye": "Turkey",
    "turkiye": "Turkey",
    "viet nam": "Vietnam",
    "democratic republic of the congo": "DR Congo",
    "drc": "DR Congo",
}

_KNOWN = {c.lower(): c for c in _ALIASES}


def canonical(country: str) -> str:
    """One spelling per country, so the twin, the profile and the news agree.

    Copes with the free-text forms an AI extractor returns ("Toronto, Canada",
    "People's Republic of China", "Taiwan (ROC)", "Republic of Chile"). Unknown
    strings come back unchanged, never guessed.
    """
    raw = (country or "").strip()
    low = raw.lower()
    if low in _CANON:
        return _CANON[low]
    if low in _KNOWN:
        return _KNOWN[low]
    # Drop parentheticals and leading formal prefixes, then try again.
    simple = re.sub(r"\(.*?\)", "", low).strip(" ,.")
    simple = re.sub(r"^(the )?(republic of|kingdom of|state of|federal republic of) ", "", simple)
    if simple in _CANON:
        return _CANON[simple]
    if simple in _KNOWN:
        return _KNOWN[simple]
    # "Toronto, Canada" / "Hsinchu, Taiwan": the country is usually last.
    if "," in simple:
        tail = simple.rsplit(",", 1)[1].strip()
        if tail in _CANON or tail in _KNOWN:
            return _CANON.get(tail) or _KNOWN[tail]
    if raw and len(raw) > 3:
        found = resolve_country(raw)
        if found:
            return found
    return raw


def surface_forms(country: str) -> list[str]:
    """All lowercase surface forms (name + demonym + cities) for a country."""
    canon = canonical(country)
    return [canon.lower(), *_ALIASES.get(canon, ())]


def _has(token: str, text_lower: str) -> bool:
    return re.search(r"\b" + re.escape(token) + r"\b", text_lower) is not None


def mentions(country: str, text: str) -> bool:
    """True if the text names the country by name, demonym, or a major city.

    ``text`` is the ORIGINAL (mixed-case) string — the bare "US" country acronym
    is matched case-sensitively so "US tariffs" registers but "tells us" does not.
    """
    canon = canonical(country)
    if any(_has(t, text.lower()) for t in surface_forms(canon)):
        return True
    if canon == "USA" and re.search(r"(?<![A-Za-z])US(?![A-Za-z])", text):
        return True
    return False


def _demonyms(country: str) -> set[str]:
    """Adjective forms ("Japanese") — these often describe buyers, not places."""
    forms = _ALIASES.get(country, ())
    return {forms[0]} if forms else set()


def resolve_country(text: str) -> str:
    """Where the event in ``text`` happened, as a canonical country, or "".

    News names several countries at once ("US tariffs hit Canadian lumber mills
    in Toronto"), so each candidate is weighed rather than taking whichever
    comes first in a fixed list:

      * a city / port / named site      +3  (the physical location)
      * "in / at / near <place>"        +2  (the event's locus)
      * the country's name              +2
      * a demonym ("Japanese buyers")   +1  (often the affected party)
      * the headline (first line)       +1

    Ties go to the earliest mention.
    """
    text = text or ""
    lower = text.lower()
    headline_len = len(lower.split("\n", 1)[0])
    best: tuple[int, int, str] | None = None  # (-score, first_pos, country)
    for country in _ALIASES:
        score, first = 0, len(lower) + 1
        demonyms = _demonyms(country)
        for form in surface_forms(country):
            for m in re.finditer(r"\b" + re.escape(form) + r"\b", lower):
                first = min(first, m.start())
                if form == country.lower():
                    score += 2
                elif form in demonyms:
                    score += 1
                else:
                    score += 3
                before = lower[max(0, m.start() - 12):m.start()]
                if re.search(r"\b(in|at|near|off|across)\s+(the\s+)?$", before):
                    score += 2
                if m.start() < headline_len:
                    score += 1
        if country == "USA":
            for m in re.finditer(r"(?<![A-Za-z])US(?![A-Za-z])", text):
                first = min(first, m.start())
                score += 2 + (1 if m.start() < headline_len else 0)
        if score and (best is None or (-score, first) < best[:2]):
            best = (-score, first, country)
    return best[2] if best else ""
