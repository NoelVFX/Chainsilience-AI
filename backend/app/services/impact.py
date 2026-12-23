"""Impact Prediction (spec module 10).

Translates a scored risk into concrete operational impact tiles: inventory
depletion, production delay, revenue loss, affected products/customers and
recovery time. Deterministic and explainable — derived from twin attributes.

Figures that the company hasn't given us are reported as "Not on file", never
filled with a made-up default: a dashboard that says $0 or "unknown" is safer
than one that shows a confident, invented number.
"""
from __future__ import annotations

from app.models.entities import Node
from app.services.digital_twin import TwinGraph
from app.services.matching import Match

NOT_ON_FILE = "Not on file"


def _fmt_money(value: float) -> str:
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:.0f}"


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def revenue_on_file(risk) -> bool:
    """False when the risk's revenue couldn't be computed (stored as 0).

    The impact tile records whether revenue was known; risks without tiles
    (older data) fall back to the stored number.
    """
    for tile in getattr(risk, "impact", None) or []:
        if tile.get("label") == "Revenue at Risk":
            return tile.get("value") != NOT_ON_FILE
    return True


def revenue_label(risk) -> str:
    """Short revenue text for risk cards: '$1.2M at risk' or 'Revenue not on file'."""
    if not revenue_on_file(risk):
        return "Revenue not on file"
    return f"{_fmt_money(risk.revenue_at_risk)} at risk"


class ImpactService:
    def predict(
        self, match: Match, graph: TwinGraph, score: int, duration_days: int | None = None
    ) -> tuple[list[dict], float]:
        """Return (impact_tiles, revenue_at_risk). Revenue is 0 when unknown.

        Every tile is either computed from the company's own data (and, for
        timing, the duration the news article states) or reads "Not on file".
        Nothing is estimated from the risk score.
        """
        supplier = match.supplier
        coverage = self._coverage_days(match, graph)
        products = self._affected_products(match, graph)

        revenues = [_num(p.attributes.get("monthly_revenue")) for p in products]
        monthly_revenue = sum(r for r in revenues if r)
        dep = _num(supplier.attributes.get("dependency_share"))
        if monthly_revenue and dep is not None:
            # The monthly revenue of the affected products that depends on
            # this supplier: both numbers are the company's own. (No loss rate
            # is applied: how much of it is actually lost depends on how long
            # the disruption outlasts the stock, which the scenarios compute
            # only when those facts are on file.)
            revenue_at_risk = monthly_revenue * dep
            revenue_tile = _fmt_money(revenue_at_risk)
        else:
            revenue_at_risk = 0.0
            revenue_tile = NOT_ON_FILE

        coverage_tile = f"{int(coverage)} days" if coverage is not None else NOT_ON_FILE
        # Timing needs the disruption's length, which only the article can
        # give: the stock runs out after `coverage` days, so production stops
        # for whatever is left of the disruption.
        duration = duration_days if duration_days and duration_days > 0 else None
        recovery_tile = f"{duration} days (per the article)" if duration else NOT_ON_FILE
        if duration is not None and coverage is not None:
            delay_days = max(0, duration - int(coverage))
            delay_tile = "None: stock covers it" if delay_days == 0 else f"{delay_days} days"
        else:
            delay_tile = NOT_ON_FILE

        customers = [
            c for c in graph.nodes.values()
            if c.type.value == "customer" and c.key in match.affected_keys
        ]

        tiles = [
            {"label": "Inventory Coverage", "value": coverage_tile},
            {"label": "Production Delay", "value": delay_tile},
            {"label": "Revenue at Risk", "value": revenue_tile},
            {"label": "Affected Products", "value": str(len(products)) if products else NOT_ON_FILE},
            {"label": "Affected Customers", "value": str(len(customers)) if customers else NOT_ON_FILE},
            {"label": "Recovery Time", "value": recovery_tile},
        ]
        return tiles, revenue_at_risk

    @staticmethod
    def _coverage_days(match: Match, graph: TwinGraph) -> int | None:
        """Days of stock left for what this supplier actually supplies.

        Uses the components the supplier SUPPLIES directly (not whichever
        component the cascade happens to list first), and the tightest one,
        since that is what stops production. ``None`` when nothing is on file.
        """
        supplied = graph.supplied_by(match.supplier.key) or match.affected_keys
        days = [
            _num(graph.nodes[k].attributes.get("coverage_days"))
            for k in supplied
            if k in graph.nodes and graph.nodes[k].type.value in {"component", "product"}
        ]
        days = [d for d in days if d is not None]
        return int(min(days)) if days else None

    @staticmethod
    def _affected_products(match: Match, graph: TwinGraph) -> list[Node]:
        return [
            graph.nodes[k]
            for k in match.affected_keys
            if k in graph.nodes and graph.nodes[k].type.value == "product"
        ]
