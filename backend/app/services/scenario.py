"""Scenario Simulator (spec module 11 + AI module 4) — RAG-enhanced.

Given a risk, simulate candidate mitigation strategies tailored to:
- the specific disruption type (earthquake, port congestion, cyberattack, etc.)
- the supplier's attributes (alt suppliers, dependency, location)
- the company's digital twin (coverage days, product revenue, factory capacity)
- the company's own records retrieved from its RAG index (twin, earlier risks,
  mitigation history) — there is no external case-study corpus

Falls back to deterministic templates when no LLM or no RAG corpus.
"""
from __future__ import annotations

import json
import re
import logging
from dataclasses import dataclass
from typing import Any

from app.core.logging import get_logger
from app.models.entities import Risk
from app.services.ai.adapter import ai_client
from app.services.rag_company import get_company_rag
from app.services.monte_carlo import MonteCarloService

logger = get_logger(__name__)


_REFERENCE_LOSS = 2_400_000.0


@dataclass(frozen=True)
class _Template:
    id: str
    name: str
    reduction: float          # 0-1
    cost_ref: float           # $ at the reference loss
    recovery_weeks: int
    financial_ref: float      # net $ impact at reference loss (negative)


# Fallback deterministic templates (used when AI unavailable or RAG empty)
_TEMPLATES: list[_Template] = [
    _Template("none", "No Action", 0.0, 0.0, 6, -2_400_000),
    _Template("switch", "Switch Supplier", 0.64, 180_000, 3, -620_000),
    _Template("air", "Use Air Freight", 0.41, 95_000, 2, -980_000),
    _Template("inventory", "Increase Safety Stock", 0.37, 140_000, 5, -1_100_000),
]


# Event-type specific strategy adjustments
_EVENT_STRATEGY_MODS: dict[str, dict[str, dict[str, float]]] = {
    "earthquake": {
        "switch": {"reduction": 0.15, "cost": 1.5, "recovery": 1.5},
        "air": {"reduction": -0.1, "cost": 2.0, "recovery": 0.5},
        "inventory": {"reduction": 0.05, "cost": 1.2, "recovery": 1.0},
    },
    "factory_fire": {
        "switch": {"reduction": 0.1, "cost": 1.3, "recovery": 1.2},
        "air": {"reduction": 0.05, "cost": 1.8, "recovery": 0.8},
        "inventory": {"reduction": 0.1, "cost": 1.0, "recovery": 1.0},
    },
    "port_congestion": {
        "switch": {"reduction": -0.05, "cost": 1.2, "recovery": 1.0},
        "air": {"reduction": 0.2, "cost": 1.5, "recovery": -0.5},
        "inventory": {"reduction": 0.15, "cost": 1.1, "recovery": 0.5},
    },
    "strike": {
        "switch": {"reduction": 0.1, "cost": 1.1, "recovery": 1.0},
        "air": {"reduction": 0.1, "cost": 1.3, "recovery": 0.5},
        "inventory": {"reduction": 0.05, "cost": 1.0, "recovery": 1.0},
    },
    "cyberattack": {
        "switch": {"reduction": -0.1, "cost": 1.5, "recovery": 1.5},
        "air": {"reduction": -0.2, "cost": 1.2, "recovery": 1.0},
        "inventory": {"reduction": 0.0, "cost": 1.0, "recovery": 1.0},
    },
    "export_restriction": {
        "switch": {"reduction": 0.2, "cost": 1.8, "recovery": 2.0},
        "air": {"reduction": -0.15, "cost": 1.5, "recovery": 1.0},
        "inventory": {"reduction": 0.1, "cost": 1.2, "recovery": 1.5},
    },
    "commodity_price": {
        "switch": {"reduction": 0.1, "cost": 1.2, "recovery": 1.0},
        "air": {"reduction": -0.1, "cost": 1.1, "recovery": 1.0},
        "inventory": {"reduction": 0.15, "cost": 1.3, "recovery": 0.5},
    },
    "weather": {
        "switch": {"reduction": 0.05, "cost": 1.2, "recovery": 1.0},
        "air": {"reduction": 0.1, "cost": 1.4, "recovery": 0.5},
        "inventory": {"reduction": 0.1, "cost": 1.1, "recovery": 1.0},
    },
}


def _money(value: float) -> str:
    v = abs(value)
    sign = "-" if value < 0 else ""
    if v >= 1_000_000:
        return f"{sign}${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{sign}${v / 1_000:.0f}K"
    return f"{sign}${v:.0f}"


def _pct(value: float) -> str:
    return f"{int(round(value * 100))}%"


def _parse_money(text: str | int | float) -> float:
    if not text:
        return 0.0
    if isinstance(text, (int, float)):
        return float(text)
    sign = -1.0 if "-" in text else 1.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMB])?", text.replace(",", ""), re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get((m.group(2) or "").lower(), 1.0)
    return sign * val * mult


def _parse_pct(text: str | int | float) -> float:
    """A 0-0.95 fraction from whatever form the model used.

    Models return 0.64, 64, "64%" or "0.64" interchangeably; anything above 1
    is read as a percentage. The result is clamped: no mitigation removes all
    risk, and a negative reduction is not a mitigation.
    """
    if isinstance(text, bool):
        return 0.0
    if isinstance(text, (int, float)):
        value = float(text)
        is_percent = value > 1
    else:
        m = re.search(r"(\d+(?:\.\d+)?)", text or "")
        if not m:
            return 0.0
        value = float(m.group(1))
        is_percent = "%" in (text or "") or value > 1
    if is_percent:
        value /= 100.0
    return max(0.0, min(0.95, value))


def _parse_weeks(value: Any, default: int = 4) -> int:
    try:
        weeks = int(round(float(re.search(r"\d+(?:\.\d+)?", str(value)).group(0))))
    except (AttributeError, TypeError, ValueError):
        return default
    return max(1, min(52, weeks))


_EVENT_TYPES = (
    "earthquake", "factory_fire", "conflict", "cyberattack", "strike",
    "port_congestion", "export_restriction", "commodity_price", "weather",
    "fuel_price",
)


def _alt_from_factor(value: Any) -> int | None:
    """Invert the "Alternative Suppliers" risk factor back to a count.

    The factor is a 0-100 RISK contribution, ``max(10, 100 - 30 * alts)``, so
    higher means FEWER alternates. 100 -> 0, 70 -> 1, 40 -> 2, 10 -> 3+.
    """
    try:
        return max(0, round((100 - float(value)) / 30))
    except (TypeError, ValueError):
        return None


class ScenarioService:
    def __init__(self) -> None:
        self.monte_carlo = MonteCarloService()
        self.rag = get_company_rag()

    def simulate(
        self,
        risk: Risk,
        twin_nodes: list[Any] = None,
        twin_edges: list[Any] = None,
    ) -> list[dict]:
        """Return this risk's mitigation scenarios.

        Returns the **persisted** set if the risk already has one (so the option
        set is stable across requests and priority changes); otherwise generates
        a fresh set. Persistence is the caller's responsibility (the router),
        which lets us regenerate only on an explicit refresh.
        """
        if risk.scenarios:
            return list(risk.scenarios)
        return self.generate(risk, twin_nodes, twin_edges)

    def generate(
        self,
        risk: Risk,
        twin_nodes: list[Any] = None,
        twin_edges: list[Any] = None,
    ) -> list[dict]:
        """Generate a fresh tailored scenario set (RAG + AI, else deterministic).

        Non-deterministic when the LLM path is used — call this only when
        (re)generating, never on every read.
        """
        context = self._build_context(risk, twin_nodes, twin_edges)
        scenarios = self._generate_with_ai(context, risk.company_id)
        if scenarios:
            return scenarios
        return self._generate_deterministic(context)

    def _build_context(
        self,
        risk: Risk,
        twin_nodes: list[Any] = None,
        twin_edges: list[Any] = None,
    ) -> dict[str, Any]:
        """Build rich context dictionary for RAG query and AI prompt."""
        event_type = self._infer_event_type(risk)

        # Supplier facts come from the company's own Digital Twin first. The
        # risk factors are 0-100 RISK contributions, not the facts themselves,
        # so they are only a fallback and must be inverted (see _alt_from_factor).
        twin_attrs: dict = {}
        coverage_hint: float | None = None
        supplier_country = ""
        if twin_nodes:
            twin_attrs, coverage_hint = self.monte_carlo.twin_context(
                twin_nodes, twin_edges or [], risk.supplier
            )
            supplier_country = next(
                (n.country for n in twin_nodes
                 if n.type.value == "supplier"
                 and n.name.lower() == (risk.supplier or "").lower()),
                "",
            ) or ""
        event_country = self._infer_event_country(risk, supplier_country)

        supplier_attrs: dict = {}
        if twin_attrs.get("alt_suppliers") is not None:
            supplier_attrs["alt_suppliers"] = int(float(twin_attrs["alt_suppliers"]))
        if twin_attrs.get("dependency_share") is not None:
            supplier_attrs["dependency_share"] = float(twin_attrs["dependency_share"])
        for f in risk.factors or []:
            label = f.get("label", "")
            if label == "Alternative Suppliers" and "alt_suppliers" not in supplier_attrs:
                alt = _alt_from_factor(f.get("value"))
                if alt is not None:
                    supplier_attrs["alt_suppliers"] = alt
            if label == "Supplier Dependency" and "dependency_share" not in supplier_attrs:
                try:
                    supplier_attrs["dependency_share"] = float(f.get("value")) / 100.0
                except (TypeError, ValueError):
                    pass

        # Inventory coverage: the twin's tightest supplied component, else the tile.
        coverage_days: float | None = coverage_hint
        if coverage_days is None:
            for t in risk.impact or []:
                if t.get("label") == "Inventory Coverage":
                    m = re.search(r"(\d+(?:\.\d+)?)", str(t.get("value", "")))
                    if m:
                        coverage_days = float(m.group(1))
                    break

        # Revenue at risk: None when the company hasn't given product revenue.
        revenue_at_risk = risk.revenue_at_risk or None

        # Monte Carlo stoppage probability (None if it could not be computed).
        stoppage_prob: float | None = None
        if twin_nodes:
            try:
                mc_inputs = self.monte_carlo.inputs_from_risk(
                    risk, twin_attrs, coverage_hint, event_type
                )
                stoppage_prob = self.monte_carlo.stoppage_probability(mc_inputs)
            except Exception:  # noqa: BLE001 — never block scenarios on the simulation
                logger.warning("Monte Carlo failed for risk %s.", risk.id, exc_info=True)

        return {
            "risk_id": risk.id,
            "event_type": event_type,
            "event_country": event_country,
            "supplier": risk.supplier,
            "supplier_attrs": supplier_attrs,
            "coverage_days": coverage_days,
            "revenue_at_risk": revenue_at_risk,
            "risk_score": risk.score,
            "risk_severity": risk.severity.value if risk.severity else "medium",
            "stoppage_probability": stoppage_prob,
            "impact_tiles": risk.impact,
            "factors": risk.factors,
            "chain": risk.chain,
            "reasoning": risk.reasoning,
        }

    def _infer_event_type(self, risk: Risk) -> str:
        """Infer event type from risk data."""
        # The chain's first entry and the title are written by the pipeline as
        # "<Country> <Event Type>", e.g. "Taiwan Port Congestion".
        for text in ((risk.chain or [""])[0], risk.title or ""):
            key = text.lower().replace(" ", "_")
            for etype in _EVENT_TYPES:
                if etype in key:
                    return etype
        # Check impact tiles
        for t in risk.impact or []:
            label = t.get("label", "").lower()
            if "earthquake" in label or "seismic" in label:
                return "earthquake"
            if "port" in label or "congestion" in label or "shipping" in label:
                return "port_congestion"
            if "fire" in label:
                return "factory_fire"
            if "strike" in label or "labour" in label or "labor" in label:
                return "strike"
            if "cyber" in label or "ransomware" in label or "hack" in label:
                return "cyberattack"
            if "export" in label or "sanction" in label or "tariff" in label:
                return "export_restriction"
            if "price" in label or "commodity" in label or "spike" in label:
                return "commodity_price"
            if "weather" in label or "typhoon" in label or "hurricane" in label or "flood" in label:
                return "weather"

        # Check chain
        chain_text = " ".join(risk.chain or []).lower()
        if "earthquake" in chain_text:
            return "earthquake"
        if "port" in chain_text or "congestion" in chain_text:
            return "port_congestion"
        if "fire" in chain_text:
            return "factory_fire"
        if "strike" in chain_text:
            return "strike"
        if "cyber" in chain_text:
            return "cyberattack"
        if "export" in chain_text:
            return "export_restriction"
        if "price" in chain_text or "commodity" in chain_text:
            return "commodity_price"
        if "weather" in chain_text or "typhoon" in chain_text:
            return "weather"

        return "disruption"

    def _infer_event_country(self, risk: Risk, supplier_country: str = "") -> str:
        """Where the event happened: the chain's trigger, then the headline,
        then the supplier's country from the twin. Never a guess from the
        supplier's NAME ("Bosch Sensortec" is not a country)."""
        from app.core.geography import resolve_country

        for text in ((risk.chain or [""])[0], risk.headline or "", risk.title or ""):
            found = resolve_country(text)
            if found:
                return found
        return supplier_country or "Unknown"

    def _generate_with_ai(self, context: dict[str, Any], company_id: int) -> list[dict] | None:
        """Use company-scoped RAG + LLM to generate tailored mitigation strategies."""
        # Debug: AI client status
        logger.info(
            "Scenario AI check: live=%s, provider=%s, model=%s",
            ai_client.live, ai_client.provider, ai_client.model or "none"
        )
        if not ai_client.live:
            logger.warning("AI client not live — falling back to deterministic")
            return None

        # Ground the prompt in THIS company's own data — its Digital Twin, scored
        # risks, triggering events and mitigation history — via the company-scoped
        # RAG index (retrieval is strictly limited to company_id).
        rag_context = ""
        if self.rag.available():
            rag_query = self._build_rag_query(context)
            rag_context = self.rag.get_context(company_id, rag_query, k=5)
            logger.info(
                "Company RAG: %d chars of grounding context for company=%s",
                len(rag_context), company_id,
            )
        else:
            logger.info("Company RAG unavailable — AI-only generation.")

        # Build the prompt with the risk context + the company's own grounding.
        prompt = self._build_ai_prompt(context, rag_context)
        logger.debug("AI prompt length: %d chars", len(prompt))

        # 3. Call LLM
        try:
            out = ai_client._chat(
                system="You are a supply-chain mitigation strategist. Generate tailored mitigation scenarios as JSON only.",
                user=prompt,
                json_mode=True,
                temperature=0.2,
            )
            if not out:
                logger.warning("AI returned empty response (likely timeout)")
                return None

            data = ai_client._extract_json(out)
            if not data or "scenarios" not in data:
                logger.warning("AI response missing 'scenarios' key: %s", data)
                return None

            scenarios = data["scenarios"]
            logger.info("AI generated %d scenarios", len(scenarios))
            for i, s in enumerate(scenarios):
                logger.debug(
                    "AI scenario %d: id=%s, name=%s, reduction=%s, cost=%s, recovery=%s, financial=%s",
                    i, s.get("id"), s.get("name"), s.get("risk_reduction"), s.get("cost"),
                    s.get("recovery_weeks"), s.get("financial_impact")
                )

            # Validate and format
            # Validate and format. Every number is parsed defensively and
            # clamped; a scenario missing its core fields is dropped rather
            # than filled with a made-up default.
            formatted = []
            seen_ids: set[str] = set()
            for i, s in enumerate(scenarios):
                if not isinstance(s, dict) or not s.get("name") or "risk_reduction" not in s:
                    continue
                sid = str(s.get("id") or f"ai_{i}")
                if sid in seen_ids:
                    sid = f"{sid}_{i}"
                seen_ids.add(sid)
                formatted.append({
                    "id": sid,
                    "name": str(s["name"])[:120],
                    "risk_reduction": _pct(_parse_pct(s.get("risk_reduction"))),
                    "cost": _money(abs(_parse_money(s.get("cost", 0)))),
                    "recovery": f"{_parse_weeks(s.get('recovery_weeks'))} weeks",
                    "financial": _money(_parse_money(s.get("financial_impact", 0))),
                    "rationale": str(s.get("rationale", ""))[:600],
                    "source": "ai_rag",
                })
            return formatted or None
        except Exception as e:
            logger.exception("AI scenario generation failed: %s", e)
            return None

    def _build_rag_query(self, context: dict[str, Any]) -> str:
        """Build a focused query for RAG retrieval."""
        parts = [
            f"supply chain mitigation {context['event_type']}",
            f"supplier {context['supplier']}",
            "risk reduction strategies",
        ]
        if context["coverage_days"] is not None and context["coverage_days"] < 21:
            parts.append("low inventory coverage")
        if context.get("supplier_attrs", {}).get("alt_suppliers", 0) == 0:
            parts.append("single source supplier no alternatives")
        return " ".join(parts)


    def _build_ai_prompt(self, context: dict[str, Any], rag_context: str) -> str:
        """Build the prompt for AI scenario generation."""
        attrs = context["supplier_attrs"]
        unknown = "not on file"
        revenue = context["revenue_at_risk"]
        dep = attrs.get("dependency_share")
        alt = attrs.get("alt_suppliers")
        cov = context["coverage_days"]
        stop = context["stoppage_probability"]

        return f"""Generate 3-4 tailored supply-chain mitigation scenarios for this specific risk.
Facts marked "{unknown}" are unknown: do not assume values for them, and say so
in the rationale where it matters.

RISK CONTEXT:
- Event Type: {context['event_type'].replace('_', ' ').title()}
- Country/Region: {context['event_country']}
- Supplier: {context['supplier']}
- Supplier Dependency: {f"{dep:.0%}" if dep is not None else unknown}
- Qualified Alternative Suppliers: {alt if alt is not None else unknown}
- Inventory Coverage: {f"{cov:.0f} days" if cov is not None else unknown}
- Revenue at Risk: {f"${revenue:,.0f}" if revenue else unknown}
- Risk Score: {context['risk_score']}/100 ({context['risk_severity']})
- Production Stoppage Probability: {f"{stop:.0%}" if stop is not None else unknown}
- Risk Factors (0-100 risk contributions, higher = riskier): {json.dumps(context['factors'])}
- Cascade Chain: {json.dumps(context['chain'])}

THIS COMPANY'S OWN RECORDS (its digital twin, earlier risks and mitigation
history; retrieved by similarity, may be partial). These are not external case
studies or industry playbooks:
{rag_context or "(none retrieved)"}

TASK:
Generate mitigation scenarios tailored to THIS SPECIFIC disruption type and supplier context.
Consider: event physics (earthquake=physical damage, port=logistics, cyber=digital, etc.),
supplier alternatives, inventory reality, geographic constraints.

RESPOND WITH JSON ONLY:
{{
  "scenarios": [
    {{
      "id": "unique_id",
      "name": "Descriptive Strategy Name",
      "risk_reduction": 0.0-1.0,
      "cost": number_usd,
      "recovery_weeks": integer,
      "financial_impact": number_usd,  // net impact (negative = loss)
      "rationale": "Why this fits this specific disruption type and context"
    }}
  ]
}}

Guidelines:
- Strategies must be specific to {context['event_type']} disruptions
- Cost should scale with the revenue at risk; if it is unknown, keep costs modest and say they are indicative
- risk_reduction is a fraction between 0 and 0.95 (0.40 means 40%)
- Risk reduction must reflect real feasibility given alternatives/coverage
- Include rationale referencing the specific context
- No "Switch Supplier" scenario if there are 0 qualified alternative suppliers; propose qualifying a new one instead, with a realistic lead time
"""

    def _generate_deterministic(self, context: dict[str, Any]) -> list[dict]:
        """Deterministic fallback: templates adjusted by event type + context."""
        event_type = context["event_type"]
        mods = _EVENT_STRATEGY_MODS.get(event_type, {})
        # Unknown revenue: show costs at the reference scale and say so.
        revenue_known = bool(context["revenue_at_risk"])
        scale = (context["revenue_at_risk"] / _REFERENCE_LOSS) if revenue_known else 1.0

        # Adjust for inventory coverage (neutral when not on file).
        coverage = context["coverage_days"]
        coverage_factor = (
            max(0.5, min(2.0, 21.0 / max(1.0, coverage))) if coverage is not None else 1.0
        )

        # Adjust for alternatives (unknown is treated cautiously, like 0).
        alt_known = context["supplier_attrs"].get("alt_suppliers")
        alt_suppliers = alt_known if alt_known is not None else 0
        alt_factor = 1.0 - min(0.3, alt_suppliers * 0.1)
        caveats = []
        if not revenue_known:
            caveats.append("costs at a reference scale because product revenue is not on file")
        if coverage is None:
            caveats.append("inventory coverage not on file")
        if alt_known is None:
            caveats.append("alternate suppliers not on file")

        out = []
        for t in _TEMPLATES:
            mod = mods.get(t.id, {})
            reduction = t.reduction
            cost = t.cost_ref
            recovery = t.recovery_weeks
            financial = t.financial_ref

            # Apply event-type modifiers
            if mod.get("reduction"):
                reduction += mod["reduction"]
            if mod.get("cost"):
                cost *= mod["cost"]
            if mod.get("recovery"):
                recovery = max(1, int(recovery * mod["recovery"]))

            # Apply context modifiers
            if t.id == "inventory":
                reduction *= coverage_factor
            if t.id == "switch":
                reduction *= alt_factor
                if alt_suppliers == 0:
                    reduction *= 0.3
                    cost *= 3.0

            # Scale costs and financials by revenue
            cost *= scale
            financial *= scale

            # Clamp
            reduction = max(0.0, min(0.95, reduction))
            recovery = max(1, min(12, recovery))

            out.append({
                "id": t.id,
                "name": t.name,
                "risk_reduction": _pct(reduction),
                "cost": _money(cost),
                "recovery": f"{recovery} weeks",
                "financial": _money(financial),
                "rationale": (
                    f"Rule-based estimate for a {event_type.replace('_', ' ')}"
                    + (f", {coverage:.0f} days of coverage" if coverage is not None else "")
                    + (f", {alt_known} alternate supplier(s)" if alt_known is not None else "")
                    + (f" ({'; '.join(caveats)})" if caveats else "")
                    + "."
                ),
                "source": "deterministic",
            })

        return out

    def get(self, risk: Risk, scenario_id: str, twin_nodes: list[Any] = None, twin_edges: list[Any] = None) -> dict | None:
        """Get a specific scenario by ID."""
        scenarios = self.simulate(risk, twin_nodes, twin_edges)
        return next((s for s in scenarios if s["id"] == scenario_id), None)