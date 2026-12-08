"""Event Matching Engine (spec module 8).

Decides WHICH of the company's suppliers an event actually threatens, using
evidence from the story itself, strongest first:

  1. the supplier is named ("Fire at Albemarle lithium refinery")
  2. a component it supplies is named ("microcontroller imports hit"), or a
     commodity that component is made of ("lithium shortage")
  3. the event happened in the supplier's country, or the story names that
     country ("tariffs on Taiwanese chips")

Dependency share only breaks ties between suppliers that already have evidence.
With no evidence at all the event is NOT bound to anyone (``None``): a quake in
Peru is not a TSMC risk just because TSMC is the biggest supplier.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from app.models.entities import Event, Node, NodeType
from app.services.digital_twin import TwinGraph

# Evidence weights. A match needs at least MIN_RELEVANCE, i.e. one real signal.
_NAMED = 0.7
_COMPONENT = 0.45
_COMPONENT_INFERRED = 0.3  # a guessed link, only counted when countries agree
_SAME_COUNTRY = 0.5
_COUNTRY_MENTIONED = 0.35
_TIE_BREAK = 0.1  # x dependency_share
MIN_RELEVANCE = 0.3

# Words that say nothing about WHICH supplier is meant. A supplier called
# "Albemarle Lithium" is identified by "Albemarle", not by "lithium".
_GENERIC = {
    "primary", "supplier", "suppliers", "supply", "global", "international",
    "group", "holdings", "inc", "ltd", "llc", "plc", "gmbh", "co", "corp",
    "corporation", "company", "limited", "industries", "industrial",
    "manufacturing", "materials", "metals", "chemicals", "electronics",
    "technology", "technologies", "systems", "solutions", "logistics", "trading",
    "products", "parts", "components", "the", "and", "factory", "plant",
    "key", "component", "cell", "cells", "module", "unit", "assembly",
}

_COMMODITIES = (
    "wafer", "silicon", "rare earth", "neodymium", "lithium", "cobalt", "nickel",
    "copper", "steel", "aluminum", "aluminium", "semiconductor", "chip", "magnet",
    "battery", "polysilicon", "graphite", "palladium", "gallium", "germanium",
    "resin", "plastic", "glass", "cotton", "rubber", "sensor", "microcontroller",
)


@dataclass
class Match:
    supplier: Node
    relevance: float  # 0-1
    affected_keys: list[str]
    evidence: list[str] = field(default_factory=list)


def _has_word(phrase: str, text: str) -> bool:
    """Whole-word (or plural) match of ``phrase`` in lowercase ``text``."""
    phrase = (phrase or "").strip().lower()
    if not phrase:
        return False
    return re.search(r"\b" + re.escape(phrase) + r"(?:s|es)?\b", text) is not None


def _is_country(token: str) -> bool:
    from app.core.geography import _ALIASES, canonical

    return canonical(token) in _ALIASES or canonical(token.title()) in _ALIASES


def _distinctive_tokens(name: str) -> list[str]:
    """Name tokens that identify this entity (not countries, generics, commodities)."""
    tokens = re.findall(r"[a-z0-9][a-z0-9\-&]*", (name or "").lower())
    return [
        t for t in tokens
        if len(t) >= 3 and t not in _GENERIC and t not in _COMMODITIES and not _is_country(t)
    ]


def _named(name: str, text: str, extra: set[str]) -> bool:
    """True if the story names this entity (full name or a distinctive token)."""
    if (name or "").lower() in extra or _has_word(name, text):
        return True
    return any(_has_word(t, text) for t in _distinctive_tokens(name))


def _component_mentioned(component: Node, text: str, extra: set[str]) -> bool:
    name = (component.name or "").lower()
    if name in extra or _has_word(name, text):
        return True
    # A commodity the component is made of ("lithium" -> "Lithium Battery Cell").
    return any(c in name and _has_word(c, text) for c in _COMMODITIES)


class MatchingService:
    def match(
        self,
        event: Event,
        graph: TwinGraph,
        text: str = "",
        named_assets: Iterable[str] = (),
    ) -> Match | None:
        """Return the supplier this event threatens, or ``None`` if none is evidenced.

        ``text`` is the news title + body; ``named_assets`` are the assets the
        relevance agent said the story touches (names from the twin).
        """
        from app.core.geography import canonical, mentions

        lowered = (text or "").lower()
        extra = {str(a).lower() for a in named_assets if a}
        event_country = canonical(event.country or "")
        if event_country.lower() == "global":
            event_country = ""

        components_hit = {
            n.key for n in graph.nodes.values()
            if n.type == NodeType.COMPONENT and _component_mentioned(n, lowered, extra)
        }

        all_components = {n.key for n in graph.nodes.values() if n.type == NodeType.COMPONENT}
        n_suppliers = sum(1 for n in graph.nodes.values() if n.type == NodeType.SUPPLIER)

        best: Match | None = None
        best_raw = 0.0
        for node in graph.nodes.values():
            if node.type != NodeType.SUPPLIER:
                continue
            relevance, evidence = 0.0, []
            supplier_country = canonical(node.country or "")
            if _named(node.name, lowered, extra):
                relevance += _NAMED
                evidence.append(f"names {node.name}")
            links = graph.supplied_by(node.key)
            # Links we had to guess: flagged at upload, or the legacy pattern
            # where every supplier was wired to every component (twins built
            # before the "supplies" column existed).
            inferred = bool((node.attributes or {}).get("supply_links_inferred")) or (
                n_suppliers > 1 and len(all_components) > 1
                and all_components <= set(links)
            )
            supplied = [k for k in links if k in components_hit]
            if inferred:
                # A guessed link only counts where the component is sourced
                # from the supplier's own country.
                supplied = [
                    k for k in supplied
                    if canonical(graph.nodes[k].country or "") in ("", supplier_country)
                ]
            if supplied:
                relevance += _COMPONENT_INFERRED if inferred else _COMPONENT
                evidence.append("names " + ", ".join(graph.nodes[k].name for k in supplied))
            if supplier_country and supplier_country.lower() != "global":
                if event_country and event_country == supplier_country:
                    relevance += _SAME_COUNTRY
                    evidence.append(f"event in {supplier_country}")
                elif text and mentions(supplier_country, text):
                    relevance += _COUNTRY_MENTIONED
                    evidence.append(f"story mentions {supplier_country}")
            if relevance < MIN_RELEVANCE:
                continue
            relevance += _TIE_BREAK * float(node.attributes.get("dependency_share", 0) or 0)
            if best is None or relevance > best_raw:
                best_raw = relevance
                best = Match(node, min(relevance, 1.0), graph.cascade(node.key), evidence)
        return best
