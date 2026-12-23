"""Scenario Simulator (spec module 11 + AI module 4) — RAG-enhanced.

Given a risk, simulate candidate mitigation strategies tailored to:
- the specific disruption type (earthquake, port congestion, cyberattack, etc.)
- the supplier's attributes (alt suppliers, dependency, location)
- the company's digital twin (coverage days, product revenue, factory capacity)
- the company's own records retrieved from its RAG index (twin, earlier risks,
  mitigation history) — there is no external case-study corpus

Every figure on an option comes from the company's own data (and the
disruption length the news article states) or reads "Not on file". The
standard options are built in ``_options_from_data``; the LLM, when available,
only proposes extra tailored options and explains them — it never supplies a
number.
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.core.logging import get_logger
from app.models.entities import Risk
from app.services.ai.adapter import ai_client
from app.services.rag_company import get_company_rag
from app.services.impact import NOT_ON_FILE
from app.services.monte_carlo import MonteCarloService

logger = get_logger(__name__)


def _money(value: float) -> str:
    v = abs(value)
    sign = "-" if value < 0 else ""
    if v >= 1_000_000:
        return f"{sign}${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{sign}${v / 1_000:.0f}K"
    return f"{sign}${v:.0f}"


def _number(value: Any) -> float | None:
    """A CSV figure as a float, or None when it is missing or not a number."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# Disruptions that hold goods up in transit rather than stopping the supplier
# from producing: only for these can flying goods in restore supply.
_LOGISTICS_EVENTS = {"port_congestion", "strike", "weather"}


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
        options = self._options_from_data(context)
        tailored = self._generate_with_ai(context, risk.company_id)
        if tailored:
            # Keep the computed No Action baseline; the model's options
            # replace the generic ones.
            return [options[0]] + tailored
        return options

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
        for col in ("switch_cost", "switch_lead_days"):
            if _number(twin_attrs.get(col)) is not None:
                supplier_attrs[col] = _number(twin_attrs[col])

        # The components this supplier supplies, with their own figures.
        components: list[dict] = []
        if twin_nodes:
            sup_node = next(
                (n for n in twin_nodes if n.type.value == "supplier"
                 and n.name.lower() == (risk.supplier or "").lower()),
                None,
            )
            if sup_node is not None:
                supplied = {e.target_key for e in twin_edges or []
                            if e.source_key == sup_node.key and e.type.value == "supplies"}
                components = [
                    {"name": n.name, **{k: _number(v) for k, v in (n.attributes or {}).items()
                                        if _number(v) is not None}}
                    for n in twin_nodes if n.key in supplied and n.type.value == "component"
                ]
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

        # Monthly revenue exposed: None when the company hasn't given product
        # revenue and dependency share.
        revenue_at_risk = risk.revenue_at_risk or None

        # Disruption length: only when the news article stated it (the impact
        # service writes "<n> days (per the article)").
        duration_days: float | None = None
        for t in risk.impact or []:
            value = str(t.get("value", ""))
            if t.get("label") == "Recovery Time" and "per the article" in value:
                m = re.search(r"(\d+(?:\.\d+)?)", value)
                duration_days = float(m.group(1)) if m else None

        # Monte Carlo stoppage probability (None if it could not be computed).
        stoppage_prob: float | None = None
        if twin_nodes:
            try:
                mc_inputs = self.monte_carlo.inputs_from_risk(
                    risk, twin_attrs, coverage_hint, event_type
                )
                if mc_inputs is not None:
                    stoppage_prob = self.monte_carlo.stoppage_probability(mc_inputs)
            except Exception:  # noqa: BLE001 — never block scenarios on the simulation
                logger.warning("Monte Carlo failed for risk %s.", risk.id, exc_info=True)

        return {
            "risk_id": risk.id,
            "event_type": event_type,
            "event_country": event_country,
            "supplier": risk.supplier,
            "supplier_attrs": supplier_attrs,
            "components": components,
            "coverage_days": coverage_days,
            "duration_days": duration_days,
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
                logger.debug("AI scenario %d: id=%s, name=%s", i, s.get("id"), s.get("name"))

            # Keep only the model's names and reasoning. Its numbers would be
            # guesses, so every figure is "Not on file"; a "do nothing" option
            # is dropped because the computed baseline already covers it.
            formatted = []
            seen_ids: set[str] = {"none"}
            for i, s in enumerate(scenarios):
                if not isinstance(s, dict) or not s.get("name"):
                    continue
                name = str(s["name"])[:120]
                if re.search(r"\b(no action|do nothing|status quo|accept the risk)\b", name, re.I):
                    continue
                sid = re.sub(r"[^a-z0-9_]+", "_", str(s.get("id") or f"ai_{i}").lower()) or f"ai_{i}"
                if sid in seen_ids:
                    sid = f"{sid}_{i}"
                seen_ids.add(sid)
                formatted.append({
                    "id": sid,
                    "name": name,
                    "risk_reduction": NOT_ON_FILE,
                    "cost": NOT_ON_FILE,
                    "recovery": NOT_ON_FILE,
                    "financial": NOT_ON_FILE,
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
- Monthly Revenue Depending on This Supplier: {f"${revenue:,.0f}" if revenue else unknown}
- Disruption Length Stated in the Article: {f"{context['duration_days']:.0f} days" if context.get("duration_days") else unknown}
- Risk Score: {context['risk_score']}/100 ({context['risk_severity']})
- Production Stoppage Probability: {f"{stop:.0%}" if stop is not None else unknown}
- Risk Factors (0-100 risk contributions, higher = riskier): {json.dumps(context['factors'])}
- Cascade Chain: {json.dumps(context['chain'])}

THIS COMPANY'S OWN RECORDS (its digital twin, earlier risks and mitigation
history; retrieved by similarity, may be partial). These are not external case
studies or industry playbooks:
{rag_context or "(none retrieved)"}

TASK:
Propose 2-3 mitigation strategies tailored to THIS disruption type and supplier
context. Consider: event physics (earthquake=physical damage, port=logistics,
cyber=digital, etc.), the alternates on file, inventory reality, geography.
Do not include a "no action" option.

RESPOND WITH JSON ONLY:
{{
  "scenarios": [
    {{
      "id": "short_snake_case_id",
      "name": "Descriptive Strategy Name",
      "rationale": "Why this fits, citing only the facts above"
    }}
  ]
}}

Rules:
- Give NO numbers of your own: no costs, percentages, durations or dollar
  amounts. Quote a figure only if it appears above; where a fact matters and is
  "{unknown}", say it is not on file
- No "Switch Supplier" strategy if there are 0 qualified alternate suppliers;
  propose qualifying a new one instead
"""

    def _options_from_data(self, context: dict[str, Any]) -> list[dict]:
        """The four standard options, priced only from the company's data.

        Each option is a way to get supply back: an alternate supplier, extra
        stock from another source, or flying goods in. Given when it restores
        supply (its lead time) and what it costs, the figures follow:

        * recovery  = min(disruption length, lead time)
        * stoppage  = max(0, recovery - inventory coverage) days
        * reduction = share of No Action's stoppage days avoided
        * financial = -(monthly revenue exposed x stoppage / 30 + cost)

        Any input that isn't on file makes the figures that need it read
        "Not on file", and the rationale names what is missing.
        """
        revenue = context["revenue_at_risk"]          # monthly, exposed
        coverage = context["coverage_days"]
        duration = context.get("duration_days")
        sup = context["supplier_attrs"]
        alt = sup.get("alt_suppliers")
        comps = context.get("components") or []
        event_key = context["event_type"]
        event = event_key.replace("_", " ")

        none_stop = (
            max(0.0, duration - coverage)
            if duration is not None and coverage is not None else None
        )

        def figures(lead: float | None, cost: float | None) -> dict:
            out = {"risk_reduction": NOT_ON_FILE, "cost": NOT_ON_FILE,
                   "recovery": NOT_ON_FILE, "financial": NOT_ON_FILE}
            if cost is not None:
                out["cost"] = _money(cost)
            if lead is None:
                return out
            if duration is None:
                out["recovery"] = f"Up to {lead:.0f} days"
                return out
            restored = min(duration, lead)
            out["recovery"] = f"{restored:.0f} days"
            if coverage is None:
                return out
            stop = max(0.0, restored - coverage)
            out["risk_reduction"] = (
                f"{round(100 * (none_stop - stop) / none_stop)}%" if none_stop else "0%"
            )
            if revenue and cost is not None:
                out["financial"] = _money(-(revenue * stop / 30.0 + cost))
            return out

        def too_late(lead: float | None) -> str:
            if lead is None or duration is None or lead < duration:
                return ""
            return (f" It takes {lead:.0f} days, which is after the {duration:.0f}-day "
                    "disruption ends, so it doesn't shorten the stoppage.")

        def needs(*pairs: tuple[str, Any]) -> str:
            missing = [label for label, value in pairs if value is None]
            return ("Not on file: " + ", ".join(missing) + ".") if missing else ""

        # --- No Action --------------------------------------------------------
        none = {"risk_reduction": "0%", "cost": "$0",
                "recovery": f"{duration:.0f} days (per the article)" if duration else NOT_ON_FILE,
                "financial": NOT_ON_FILE}
        if none_stop is not None and revenue:
            loss = revenue * none_stop / 30.0
            none["financial"] = _money(-loss) if loss else "$0"
            none_why = (
                f"Your {coverage:.0f} days of stock cover "
                + ("all" if none_stop == 0 else f"{duration - none_stop:.0f}")
                + f" of the {duration:.0f}-day disruption the article describes"
                + ("." if none_stop == 0 else
                   f", so production would stop for about {none_stop:.0f} days, losing "
                   f"{_money(loss)} of the {_money(revenue)} of monthly revenue that "
                   f"depends on this supplier ({_money(revenue)} x {none_stop:.0f} / 30).")
            )
        else:
            none_why = "Doing nothing costs nothing up front. The loss can't be computed. " + needs(
                ("how long the disruption lasts (the article doesn't say)", duration),
                ("inventory coverage", coverage),
                ("monthly_revenue and dependency_share", revenue),
            )

        # --- Switch Supplier ----------------------------------------------------
        if alt is None:
            switch = figures(None, None)
            switch_why = "Alternate suppliers are not on file (alt_suppliers)."
        elif alt == 0:
            switch = figures(None, None)
            switch_why = ("No qualified alternate supplier is on file, so switching means "
                          "qualifying a new one first.")
        else:
            lead, cost = sup.get("switch_lead_days"), sup.get("switch_cost")
            switch = figures(lead, cost)
            switch_why = (f"{alt:.0f} qualified alternate supplier(s) on file"
                          + (f"; they deliver in {lead:.0f} days" if lead is not None else "")
                          + (f" at a one-off cost of {_money(cost)}" if cost is not None else "")
                          + "." + too_late(lead) + " "
                          + needs(("switch_lead_days", lead), ("switch_cost", cost)))

        # --- Increase Safety Stock (extra stock from another source) -----------
        def all_of(field: str) -> list[float] | None:
            values = [c.get(field) for c in comps]
            return values if comps and None not in values else None

        covs, usage, unit = all_of("coverage_days"), all_of("daily_usage"), all_of("unit_cost")
        restock = all_of("restock_lead_days")
        stock_cost = (
            sum(max(0.0, duration - c) * u * p for c, u, p in zip(covs, usage, unit))
            if duration is not None and covs and usage and unit else None
        )
        stock = figures(max(restock) if restock else None, stock_cost)
        if none_stop is not None:
            stock_why = (
                f"Your {coverage:.0f} days of stock already cover the {duration:.0f}-day disruption. "
                if none_stop == 0 else
                f"To ride out the {duration:.0f}-day disruption you need about "
                f"{none_stop:.0f} more days of stock on top of the {coverage:.0f} on hand"
                + (f", costing {_money(stock_cost)} (extra days x daily_usage x unit_cost)"
                   if stock_cost is not None else "")
                + ". "
            )
        else:
            stock_why = "The gap can't be sized without the disruption length and inventory coverage. "
        stock_why += too_late(max(restock) if restock else None).strip() + " "
        stock_why += needs(("daily_usage", usage), ("unit_cost", unit),
                           ("restock_lead_days", restock))

        # --- Use Air Freight (only restores supply held up in transit) ---------
        if event_key not in _LOGISTICS_EVENTS:
            air = figures(None, None)
            air_why = (f"Flying goods in speeds up delivery but can't replace output the "
                       f"supplier can't make during a {event}.")
        else:
            air_cost_day, air_lead = all_of("air_freight_cost_per_day"), all_of("air_freight_lead_days")
            air_cost = (
                sum(max(0.0, duration - c) * d for c, d in zip(covs, air_cost_day))
                if duration is not None and covs and air_cost_day else None
            )
            air = figures(max(air_lead) if air_lead else None, air_cost)
            air_why = (f"Bypasses the {event} by flying the components in"
                       + (f", costing {_money(air_cost)} for the days your stock doesn't cover"
                          if air_cost is not None else "")
                       + "." + too_late(max(air_lead) if air_lead else None) + " "
                       + needs(("air_freight_cost_per_day", air_cost_day),
                                      ("air_freight_lead_days", air_lead)))

        def option(oid, name, why, figs):
            return {"id": oid, "name": name, **figs, "rationale": why.strip(),
                    "source": "company_data"}

        return [
            option("none", "No Action", none_why, none),
            option("switch", "Switch Supplier", switch_why, switch),
            option("air", "Use Air Freight", air_why, air),
            option("inventory", "Increase Safety Stock", stock_why, stock),
        ]

    def get(self, risk: Risk, scenario_id: str, twin_nodes: list[Any] = None, twin_edges: list[Any] = None) -> dict | None:
        """Get a specific scenario by ID."""
        scenarios = self.simulate(risk, twin_nodes, twin_edges)
        return next((s for s in scenarios if s["id"] == scenario_id), None)