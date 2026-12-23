"""Deterministic multi-objective mitigation comparison.

Ranks mitigation options (No Action / Switch Supplier / Air Freight / Increase
Safety Stock …) by a weighted utility:

    U(a) = βS·Service(a) + βF·NetFinancialImpact(a)
         + βR·ReducedRisk(a) − βI·ImplementationCost(a)

where each objective is min-max normalised to 0–1 across the candidate set so the
weights are comparable. The user's chosen priority raises that objective's weight,
so the option that best serves the priority gets the highest U and sorts first.
Purely deterministic — same inputs always yield the same ranking.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# β weights per priority. Every objective keeps a base weight of 1.0; the
# prioritised objective is amplified so it dominates the ranking.
_BASE = {"service": 1.0, "financial": 1.0, "risk": 1.0, "cost": 1.0}
_AMPLIFIED = 4.0
_PRIORITIES = {
    "balanced": _BASE,
    "recovery": {**_BASE, "service": _AMPLIFIED},     # shortest service recovery
    "financial": {**_BASE, "financial": _AMPLIFIED},  # best net financial impact
    "risk": {**_BASE, "risk": _AMPLIFIED},            # most reduced risk
    "cost": {**_BASE, "cost": _AMPLIFIED},            # lowest implementation cost
}


def _money(text: str) -> float | None:
    """Parse "$180K" / "-$1.1M" / "$0" → float dollars; None for "Not on file"."""
    if not text:
        return None
    sign = -1.0 if "-" in text else 1.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMB])?", text.replace(",", ""), re.IGNORECASE)
    if not m:
        return None
    value = float(m.group(1))
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get((m.group(2) or "").lower(), 1.0)
    return sign * value * mult


def _pct(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)", text or "")
    return (float(m.group(1)) / 100.0) if m else None


def _weeks(text: str) -> float | None:
    """Recovery in weeks; values given in days are converted."""
    m = re.search(r"(\d+(?:\.\d+)?)", text or "")
    if not m:
        return None
    value = float(m.group(1))
    return value / 7.0 if "day" in (text or "").lower() else value


def _minmax(values: list[float | None]) -> list[float]:
    # An objective with a missing value for any option is left out of the
    # comparison (neutral for all) rather than reading "Not on file" as $0.
    if any(v is None for v in values):
        return [0.5 for _ in values]
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.5 for _ in values]  # all equal → neutral
    return [(v - lo) / (hi - lo) for v in values]


@dataclass
class _Terms:
    service: float       # higher = faster recovery (better)
    financial: float     # higher = less negative net impact (better)
    reduced_risk: float  # higher = more risk removed (better)
    impl_cost: float     # higher = more expensive (worse; subtracted)


class MitigationScorer:
    PRIORITIES = tuple(_PRIORITIES.keys())

    def rank(self, scenarios: list[dict], priority: str = "balanced") -> list[dict]:
        """Rank the options whose four figures are all on file; list the rest
        after them, unranked (rank 0), since any place they took would rest on
        figures that aren't there."""
        priced = [s for s in scenarios if self.priced(s)]
        unranked = [{**s, "rank": 0, "score": 0} for s in scenarios if not self.priced(s)]
        if len(priced) < 2:
            return [{**s, "rank": 0, "score": 0} for s in scenarios]
        return self._rank_priced(priced, priority) + unranked

    @staticmethod
    def priced(scenario: dict) -> bool:
        return None not in (
            _pct(scenario["risk_reduction"]), _money(scenario["cost"]),
            _weeks(scenario["recovery"]), _money(scenario["financial"]),
        )

    @classmethod
    def comparable(cls, scenarios: list[dict]) -> bool:
        """True when at least two options have all their figures on file."""
        return sum(cls.priced(s) for s in scenarios) >= 2

    def _rank_priced(self, scenarios: list[dict], priority: str) -> list[dict]:
        weights = _PRIORITIES.get(priority, _BASE)

        reductions = [_pct(s["risk_reduction"]) for s in scenarios]
        costs = [_money(s["cost"]) for s in scenarios]
        recoveries = [_weeks(s["recovery"]) for s in scenarios]
        financials = [_money(s["financial"]) for s in scenarios]

        # Normalise each objective to 0-1 (higher = better for that objective).
        risk_n = _minmax(reductions)
        # Service: shorter recovery is better → invert.
        service_n = _minmax([None if r is None else -r for r in recoveries])
        fin_n = _minmax(financials)  # less negative is already larger → better
        cost_n = _minmax(costs)      # higher cost = worse; subtracted below

        # Debug logging
        import logging
        logger = logging.getLogger(__name__)
        logger.info(
            "Mitigation ranking: priority=%s, weights=%s, "
            "reductions=%s, costs=%s, recoveries=%s, financials=%s",
            priority, weights, reductions, costs, recoveries, financials
        )
        logger.info(
            "Normalized: risk_n=%s, service_n=%s, fin_n=%s, cost_n=%s",
            risk_n, service_n, fin_n, cost_n
        )

        # Balanced multi-objective utility U(a) (used for "balanced" and as the
        # tiebreaker for a specific priority).
        utilities: list[float] = []
        for i in range(len(scenarios)):
            u = (
                weights["service"] * service_n[i]
                + weights["financial"] * fin_n[i]
                + weights["risk"] * risk_n[i]
                - weights["cost"] * cost_n[i]
            )
            utilities.append(u)

        # "Fit" = how well each option serves the CHOSEN priority (0-1, higher is
        # better). For a specific priority this is the objective itself, so the
        # ranking leads with it (e.g. cost priority ⇒ cheapest first). Balanced
        # uses the normalised U(a).
        if priority == "cost":
            fit = [1.0 - c for c in cost_n]        # lower cost ⇒ better fit
        elif priority == "risk":
            fit = risk_n                            # more reduction ⇒ better
        elif priority == "recovery":
            fit = service_n                         # faster recovery ⇒ better
        elif priority == "financial":
            fit = fin_n                             # less negative ⇒ better
        else:
            fit = _minmax(utilities)                # balanced

        logger.info(
            "Mitigation ranking priority=%s fit=%s U=%s",
            priority, [round(f, 3) for f in fit], [round(u, 3) for u in utilities],
        )

        ranked = [
            {**s, "utility": round(utilities[i], 4),
             "fit": round(fit[i], 4), "score": round(fit[i] * 100)}
            for i, s in enumerate(scenarios)
        ]
        # Primary: fit for the chosen objective; tiebreak: balanced utility.
        ranked.sort(key=lambda s: (s["fit"], s["utility"]), reverse=True)
        for rank, s in enumerate(ranked, start=1):
            s["rank"] = rank
        return ranked
