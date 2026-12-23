"""AI Recommendation Agent (spec module 12).

Turns a scored risk + simulated scenarios into prioritised, ownable actions
(immediate / short-term / long-term) with benefit, cost, department and deadline.
"""
from __future__ import annotations

import re
from datetime import timedelta
from dataclasses import dataclass

from app.core.logging import get_logger
from app.models.entities import ActionStatus, Risk, Severity
from app.models.entities import _utcnow
from app.services.ai.adapter import ai_client
from app.services.impact import NOT_ON_FILE, revenue_on_file
from app.services.scenario import ScenarioService

logger = get_logger(__name__)


_FIGURE = re.compile(r"-?\$\s?\d[\d,]*(?:\.\d+)?\s*[KMB]?|\d+(?:\.\d+)?\s*%", re.IGNORECASE)


def _known_figures_only(text: str, allowed: set[str]) -> str:
    """Return ``text`` if every dollar or percentage figure in it is one that is
    on file; otherwise "Not on file" (the model invented a number)."""
    for figure in _FIGURE.findall(text or ""):
        if figure.replace(" ", "") not in allowed:
            return NOT_ON_FILE
    return text


@dataclass
class Recommendation:
    title: str
    priority: Severity
    department: str
    estimated_benefit: str
    estimated_cost: str
    deadline: str
    horizon: str  # immediate | short_term | long_term


class RecommendationService:
    def __init__(self, scenario_service: ScenarioService) -> None:
        self.scenario_service = scenario_service

    def recommend(self, risk: Risk) -> list[Recommendation]:
        scenarios = {s["id"]: s for s in self.scenario_service.simulate(risk)}

        # AI path (Nemotron): generate contextual, prioritised actions.
        ai_recs = self._ai_recommendations(risk, list(scenarios.values()))
        if ai_recs:
            return ai_recs

        return self._deterministic(risk, scenarios)

    def _ai_recommendations(self, risk: Risk, scenarios: list[dict]) -> list[Recommendation]:
        raw = ai_client.recommend_actions(
            {
                "risk_title": risk.title,
                "severity": risk.severity.value,
                "score": risk.score,
                # None, not 0, when the company's revenue isn't on file.
                "revenue_at_risk": (
                    risk.revenue_at_risk if revenue_on_file(risk) and risk.revenue_at_risk else None
                ),
                "supplier": risk.supplier,
                "reasoning": risk.reasoning,
                "scenarios": scenarios,
            }
        )
        if not raw:
            return []
        base = _utcnow()
        # The model may only repeat figures that are already on file (the
        # options' own figures); anything else it wrote is replaced.
        allowed = {str(s.get(k, "")) for s in scenarios for k in ("cost", "financial", "risk_reduction")}
        out: list[Recommendation] = []
        for item in raw[:4]:
            try:
                priority = Severity(str(item.get("priority", "medium")).lower())
            except ValueError:
                priority = Severity.MEDIUM
            days = int(item.get("days_to_deadline", 7) or 7)
            out.append(
                Recommendation(
                    title=str(item.get("title", "Mitigation action")),
                    priority=priority,
                    department=str(item.get("department", "Operations")),
                    estimated_benefit=_known_figures_only(str(item.get("estimated_benefit", "")), allowed),
                    estimated_cost=_known_figures_only(str(item.get("estimated_cost", "")), allowed)
                    or NOT_ON_FILE,
                    deadline=(base + timedelta(days=days)).strftime("%b %d"),
                    horizon=str(item.get("horizon", "short_term")),
                )
            )
        if out:
            logger.info("Recommendation agent (%s) produced %d actions.", ai_client.provider, len(out))
        return out

    def _deterministic(self, risk: Risk, scenarios: dict) -> list[Recommendation]:
        base = _utcnow()

        def deadline(days: int) -> str:
            return (base + timedelta(days=days)).strftime("%b %d")

        recs: list[Recommendation] = []
        # Immediate: customer comms always warranted for critical/high risk.
        if risk.severity in {Severity.CRITICAL, Severity.HIGH}:
            recs.append(
                Recommendation(
                    f"Draft customer notification — {risk.title}",
                    Severity.HIGH, "Customer Success",
                    "Protect key accounts", "Staff time only", deadline(1), "immediate",
                )
            )
        # Short-term: the option with the highest risk reduction ON FILE (never
        # 'none'); with no reduction on file there is no basis to pick one.
        best = max(
            (s for s in scenarios.values()
             if s["id"] != "none" and re.fullmatch(r"\d+%", str(s.get("risk_reduction", "")))),
            key=lambda s: int(s["risk_reduction"].rstrip("%")),
            default=None,
        )
        if best:
            recs.append(
                Recommendation(
                    f"{best['name']} — {risk.title}",
                    Severity.CRITICAL if risk.severity == Severity.CRITICAL else Severity.HIGH,
                    "Procurement", f"{best['risk_reduction']} risk reduction",
                    best["cost"], deadline(3), "short_term",
                )
            )
        # Long-term: resilience — qualify an alternate supplier / raise safety stock.
        recs.append(
            Recommendation(
                "Qualify alternate supplier & raise safety stock",
                Severity.MEDIUM, "Operations",
                "Structural resilience",
                scenarios.get("inventory", {}).get("cost", NOT_ON_FILE),
                deadline(21), "long_term",
            )
        )
        return recs

    @staticmethod
    def initial_status() -> ActionStatus:
        return ActionStatus.RECOMMENDED
