"""Risk Scoring Engine (spec module 9) — explainable, factor-based scoring.

Produces a 0-100 composite score plus the individual factor breakdown the UI
renders as progress bars, so every score is fully explainable.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.models.entities import Event, Node, Severity

_SEVERITY_WEIGHT = {
    Severity.CRITICAL: 92,
    Severity.HIGH: 74,
    Severity.MEDIUM: 55,
    Severity.LOW: 30,
}

# Relative weight of each factor in the composite score (sums to 1.0).
_FACTOR_WEIGHTS = {
    "Event Severity": 0.30,
    "Supplier Dependency": 0.25,
    "Inventory Coverage": 0.15,
    "Alternative Suppliers": 0.15,
    "Geographic Exposure": 0.15,
}


def _num(value) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


@dataclass
class ScoreResult:
    score: int
    severity: Severity
    confidence: float
    factors: list[dict]


class RiskScoringService:
    def score(self, event: Event, supplier: Node, coverage_days: int | None = None) -> ScoreResult:
        from app.core.geography import canonical

        attrs = supplier.attributes or {}
        dep = _num(attrs.get("dependency_share"))
        alt = _num(attrs.get("alt_suppliers"))

        # A factor the company hasn't given us data for is NOT ON FILE (None):
        # it is left out of the score rather than filled with a stand-in value,
        # the remaining weights are rescaled, and confidence drops for each gap.
        missing = sum(v is None for v in (dep, alt, coverage_days))
        factors: dict[str, int | None] = {
            "Event Severity": _SEVERITY_WEIGHT[event.severity],
            "Supplier Dependency": round(dep * 100) if dep is not None else None,
            # Less coverage => higher risk contribution.
            "Inventory Coverage": (
                max(0, 100 - min(coverage_days, 60) * 100 // 60)
                if coverage_days is not None else None
            ),
            # More alternates => lower risk contribution.
            "Alternative Suppliers": max(10, 100 - int(alt) * 30) if alt is not None else None,
            "Geographic Exposure": 76 if canonical(event.country or "") in {"Taiwan", "China"} else 50,
        }

        known = {k: w for k, w in _FACTOR_WEIGHTS.items() if factors[k] is not None}
        composite = sum(factors[k] * w for k, w in known.items()) / sum(known.values())
        score = int(round(composite))
        severity = self._band(score)
        confidence = round(max(0.3, min(0.95, 0.55 + event.confidence * 0.4) - 0.1 * missing), 2)

        factor_list = [
            {"label": k, "value": int(v) if v is not None else None} for k, v in factors.items()
        ]
        return ScoreResult(score=score, severity=severity, confidence=confidence, factors=factor_list)

    @staticmethod
    def _band(score: int) -> Severity:
        if score >= 80:
            return Severity.CRITICAL
        if score >= 65:
            return Severity.HIGH
        if score >= 45:
            return Severity.MEDIUM
        return Severity.LOW
