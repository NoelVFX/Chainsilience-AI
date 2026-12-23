"""AI Event Extraction (spec module 2 + 7).

Converts a free-text news item into a structured disruption ``Event``. Uses the
LLM when available and otherwise a transparent keyword classifier so extraction
always works offline.
"""
from __future__ import annotations

import re

from app.models.entities import Event, NewsItem, Severity
from app.services.ai.adapter import ai_client

# Keyword → (event type, base severity) for the deterministic fallback.
_KEYWORDS: list[tuple[tuple[str, ...], str, Severity]] = [
    (("earthquake", "quake", "magnitude"), "earthquake", Severity.CRITICAL),
    (("fire", "explosion", "blaze"), "factory_fire", Severity.CRITICAL),
    (("war", "missile", "conflict", "attack on"), "conflict", Severity.CRITICAL),
    (("cyberattack", "ransomware", "hack"), "cyberattack", Severity.HIGH),
    (("strike", "walkout", "labour", "labor dispute"), "strike", Severity.HIGH),
    (("congestion", "delay", "backlog", "canal", "port"), "port_congestion", Severity.HIGH),
    (("export control", "export restriction", "sanction", "tariff", "ban"),
     "export_restriction", Severity.MEDIUM),
    (("shortage", "price", "spike", "surge"), "commodity_price", Severity.MEDIUM),
    (("typhoon", "hurricane", "flood", "storm", "weather"), "weather", Severity.MEDIUM),
    (("fuel", "bunker", "oil price"), "fuel_price", Severity.LOW),
]

_COUNTRIES = [
    "Taiwan", "China", "Japan", "USA", "United States", "Vietnam", "Malaysia",
    "Netherlands", "Germany", "Egypt", "Philippines", "Korea", "South Korea",
    "India", "Poland", "France", "Italy", "Spain", "Mexico", "Brazil", "Canada",
    "United Kingdom", "UK", "Indonesia", "Thailand", "Turkey", "Singapore",
    "Australia", "Bangladesh", "Ukraine", "Russia", "Saudi Arabia", "UAE",
]


def _matches(word: str, lowered: str) -> bool:
    """Whole-word match allowing common inflections (plural/verb endings).

    Uses a leading word boundary + optional suffix so 'tariff' also matches
    'tariffs' and 'delay' matches 'delays'/'delayed', while 'war' still does NOT
    match 'warn'/'warning'/'toward'.
    """
    return re.search(r"\b" + re.escape(word) + r"(?:s|es|d|ed|ing)?\b", lowered) is not None


_ORDER = [Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]

# Language that says the event was small or is already over.
_MINOR = (
    "minor", "small", "slight", "tremor", "no damage", "no major damage",
    "no injuries", "no casualties", "no impact", "unaffected", "resumes",
    "resumed", "reopens", "reopened", "back to normal", "contained", "brief",
)
# Language that says the event was large or is stopping production.
_MAJOR = (
    "devastat", "massive", "major", "catastroph", "destroy", "halts", "halted",
    "shut down", "shuts", "force majeure", "evacuat", "collapse", "weeks",
)


def _shift(severity: Severity, steps: int) -> Severity:
    i = _ORDER.index(severity) + steps
    return _ORDER[max(0, min(len(_ORDER) - 1, i))]


def _grade(text: str, etype: str, base: Severity) -> Severity:
    """Grade severity from the story, not just its category.

    A quake's magnitude sets the band (a 3.1 tremor is not a 7.6 quake), and
    wording that the event was minor or already over lowers it one step, while
    wording that production stopped raises it one step.
    """
    lowered = text.lower()
    severity = base
    if etype == "earthquake":
        m = re.search(r"(?:magnitude|m)\s*-?\s*(\d(?:\.\d)?)|(\d(?:\.\d)?)\s*(?:-|\s)?magnitude", lowered)
        if m:
            mag = float(m.group(1) or m.group(2))
            severity = (
                Severity.LOW if mag < 5.0 else Severity.MEDIUM if mag < 6.0
                else Severity.HIGH if mag < 7.0 else Severity.CRITICAL
            )
    minor = any(w in lowered for w in _MINOR)
    major = any(w in lowered for w in _MAJOR)
    if minor and not major:
        severity = _shift(severity, -1)
    elif major and not minor and severity != Severity.CRITICAL:
        severity = _shift(severity, +1)
    return severity


def _classify(text: str) -> tuple[str, Severity]:
    lowered = text.lower()
    for needles, etype, sev in _KEYWORDS:
        if any(_matches(n, lowered) for n in needles):
            return etype, _grade(text, etype, sev)
    return "disruption", _grade(text, "disruption", Severity.MEDIUM)


def _detect_country(text: str) -> str:
    # Resolve by name, demonym ("Canadian") or major city ("Ottawa"), not just
    # the bare country word — news rarely spells the country out.
    from app.core.geography import resolve_country

    return resolve_country(text)


class EventExtractionService:
    """Extract a structured event from a news item."""

    def extract(self, news: NewsItem) -> Event:
        text = f"{news.title}\n{news.body}"
        etype, severity = _classify(text)
        country = _detect_country(text)
        confidence = 0.7
        duration_days = 0  # 0 = the article doesn't say how long it lasts

        # Upgrade with the LLM when configured; merge over the rule-based base.
        llm = ai_client.extract_event(news.title, news.body)
        if llm:
            try:
                duration_days = max(0, min(365, int(float(llm.get("duration_days") or 0))))
            except (TypeError, ValueError):
                duration_days = 0
            from app.core.geography import canonical

            etype = llm.get("type", etype)
            # Models answer "Toronto, Canada" or "Taiwan (ROC)"; store one spelling
            # so it lines up with the supplier's country in the twin.
            country = canonical(str(llm.get("country") or "")) or country
            try:
                severity = Severity(str(llm.get("severity", severity.value)).lower())
            except ValueError:
                pass
            confidence = float(llm.get("confidence", confidence))

        return Event(
            news_id=news.id,
            type=etype,
            country=country,
            location=country,
            severity=severity,
            confidence=confidence,
            duration_days=duration_days,
            summary=ai_client.summarize(news.title, news.body),
        )
