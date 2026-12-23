"""Missing company data must read "Not on file", never a stand-in number.

Covers every place that used to fill a gap with a default: the score
breakdown, the impact tiles, the Monte Carlo stoppage tile, the mitigation
options and their ranking, recommendations, and the email / executive-report
fallbacks.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.entities import Risk, Severity  # noqa: E402
from app.services.ai.adapter import ai_client  # noqa: E402
from app.services.email_gen import EmailService  # noqa: E402
from app.services.impact import NOT_ON_FILE, ImpactService  # noqa: E402
from app.services.matching import MatchingService  # noqa: E402
from app.services.mitigation_scoring import MitigationScorer  # noqa: E402
from app.services.monte_carlo import MonteCarloService  # noqa: E402
from app.services.risk_scoring import RiskScoringService  # noqa: E402
from app.services.scenario import ScenarioService  # noqa: E402

from tests.test_risk_accuracy import (  # noqa: E402
    CO, S, _Offline, _edges, _event, _graph, _node, _nodes,
)


def _tiles(tiles: list[dict]) -> dict[str, str]:
    return {t["label"]: t["value"] for t in tiles}


class ScoreBreakdownTests(_Offline):
    def test_missing_supplier_data_is_not_on_file_not_50(self) -> None:
        bare = _node("x", S, "X", "Germany")
        result = RiskScoringService().score(_event("Germany"), bare, coverage_days=None)
        factors = {f["label"]: f["value"] for f in result.factors}
        self.assertIsNone(factors["Supplier Dependency"])
        self.assertIsNone(factors["Inventory Coverage"])
        self.assertIsNone(factors["Alternative Suppliers"])
        # The score comes only from what is known: event severity (critical,
        # 92) and geography (50 outside Taiwan/China), reweighted.
        self.assertEqual(result.score, round((92 * 0.30 + 50 * 0.15) / 0.45))

    def test_known_data_scores_as_before(self) -> None:
        result = RiskScoringService().score(_event("Taiwan"), _nodes()[1], coverage_days=12)
        self.assertTrue(all(f["value"] is not None for f in result.factors))

    def test_ai_cannot_fill_a_missing_factor(self) -> None:
        from app.services.pipeline import IntelligencePipeline

        g = _graph()
        m = MatchingService().match(_event("Taiwan"), g, text="TSMC")
        factors = [{"label": "Event Severity", "value": 92},
                   {"label": "Supplier Dependency", "value": None}]
        data = {"factors": [{"label": "Supplier Dependency", "value": 60},
                            {"label": "Event Severity", "value": 85}]}
        with patch.object(type(ai_client), "live", new_callable=PropertyMock, return_value=True), \
                patch.object(ai_client, "assess_risk", return_value=data):
            out = IntelligencePipeline._ai_assess(
                object.__new__(IntelligencePipeline), _event("Taiwan"), m,
                70, Severity.HIGH, 0.7, 0.0, factors, [],
            )
        got = {f["label"]: f["value"] for f in out[4]}
        self.assertEqual(got["Event Severity"], 85)
        self.assertIsNone(got["Supplier Dependency"])


class ImpactTimingTests(_Offline):
    def _predict(self, duration_days=None):
        g = _graph()
        m = MatchingService().match(_event("Taiwan"), g, text="TSMC")
        tiles, _ = ImpactService().predict(m, g, score=90, duration_days=duration_days)
        return _tiles(tiles)

    def test_no_stated_duration_means_no_recovery_or_delay_figure(self) -> None:
        tiles = self._predict()
        self.assertEqual(tiles["Recovery Time"], NOT_ON_FILE)
        self.assertEqual(tiles["Production Delay"], NOT_ON_FILE)
        self.assertEqual(tiles["Inventory Coverage"], "12 days")

    def test_stated_duration_drives_timing(self) -> None:
        tiles = self._predict(duration_days=30)
        self.assertEqual(tiles["Recovery Time"], "30 days (per the article)")
        self.assertEqual(tiles["Production Delay"], "18 days")  # 30 - 12 days of stock
        self.assertEqual(self._predict(duration_days=5)["Production Delay"], "None: stock covers it")


class StoppageProbabilityTests(_Offline):
    def _risk(self, impact):
        return Risk(id=3, company_id=CO, title="t", supplier="TSMC", score=80,
                    severity=Severity.HIGH, impact=impact, factors=[])

    def test_needs_coverage_and_alternates_on_file(self) -> None:
        mc = MonteCarloService()
        no_cov = mc.stoppage_tile(self._risk([]), {"alt_suppliers": 1}, None, "earthquake",
                                  iterations=200)
        self.assertEqual(no_cov["value"], NOT_ON_FILE)
        no_alt = mc.stoppage_tile(self._risk([{"label": "Inventory Coverage", "value": "12 days"}]),
                                  {}, None, "earthquake", iterations=200)
        self.assertEqual(no_alt["value"], NOT_ON_FILE)
        both = mc.stoppage_tile(self._risk([{"label": "Inventory Coverage", "value": "12 days"}]),
                                {"alt_suppliers": 0}, None, "earthquake", iterations=200)
        self.assertTrue(both["value"].endswith("%"))


class MitigationOptionTests(_Offline):
    def _risk(self, revenue: float, duration: int | None = None) -> Risk:
        recovery = f"{duration} days (per the article)" if duration else NOT_ON_FILE
        return Risk(id=5, company_id=CO, title="Taiwan Earthquake — TSMC", supplier="TSMC",
                    severity=Severity.HIGH, score=80, revenue_at_risk=revenue, factors=[],
                    impact=[{"label": "Recovery Time", "value": recovery}],
                    chain=["Taiwan Earthquake", "Supplier: TSMC"])

    def _options(self, risk: Risk) -> dict[str, dict]:
        return {o["id"]: o for o in ScenarioService().generate(risk, _nodes(), _edges())}

    def test_only_no_action_has_figures_without_more_data(self) -> None:
        opts = self._options(self._risk(0.0))
        self.assertEqual(list(opts), ["none", "switch", "air", "inventory"])
        none = opts["none"]
        self.assertEqual((none["risk_reduction"], none["cost"]), ("0%", "$0"))
        self.assertEqual((none["recovery"], none["financial"]), (NOT_ON_FILE, NOT_ON_FILE))
        for oid in ("switch", "air", "inventory"):
            for field in ("risk_reduction", "cost", "recovery", "financial"):
                self.assertEqual(opts[oid][field], NOT_ON_FILE, (oid, field))
            self.assertNotIn("$", opts[oid]["rationale"])

    def test_no_action_loss_comes_from_the_data(self) -> None:
        # $6.6M/month exposed; the 30-day disruption outlasts 12 days of stock
        # by 18 days: 6.6M × 18 / 30 = $3.96M.
        opts = self._options(self._risk(6_600_000, duration=30))
        self.assertEqual(opts["none"]["financial"], "-$4.0M")
        self.assertEqual(opts["none"]["recovery"], "30 days (per the article)")
        self.assertIn("18 more days of stock", opts["inventory"]["rationale"])
        self.assertIn("No qualified alternate", opts["switch"]["rationale"])
        self.assertEqual(opts["inventory"]["cost"], NOT_ON_FILE)

    def _priced(self, chain0: str) -> dict[str, dict]:
        """TSMC with one qualified alternate and the mitigation columns filled."""
        nodes = _nodes()
        by_key = {n.key: n for n in nodes}
        by_key["sup_tsmc"].attributes.update(alt_suppliers=1, switch_lead_days=20, switch_cost=150_000)
        by_key["cmp_mcu"].attributes.update(
            daily_usage=2000, unit_cost=4.5, restock_lead_days=10,
            air_freight_cost_per_day=3000, air_freight_lead_days=3,
        )
        risk = self._risk(6_600_000, duration=30)
        risk.chain = [chain0, "Supplier: TSMC"]
        return {o["id"]: o for o in ScenarioService().generate(risk, nodes, _edges())}

    def test_options_are_priced_from_the_csv_figures(self) -> None:
        opts = self._priced("Taiwan Earthquake")
        # 30-day disruption, 12 days of stock: No Action stops for 18 days.
        # Switch: alternate delivers on day 20 -> 8 days stopped.
        sw = opts["switch"]
        self.assertEqual(sw["recovery"], "20 days")
        self.assertEqual(sw["risk_reduction"], "56%")          # (18 - 8) / 18
        self.assertEqual(sw["cost"], "$150K")
        self.assertEqual(sw["financial"], "-$1.9M")            # 6.6M x 8/30 + 150K
        # Stock: 18 days x 2,000/day x $4.50 = $162K, arriving day 10 -> no stoppage.
        st = opts["inventory"]
        self.assertEqual((st["cost"], st["risk_reduction"], st["financial"]), ("$162K", "100%", "-$162K"))
        # An earthquake stops the supplier producing: flying goods in can't help.
        self.assertEqual(opts["air"]["cost"], NOT_ON_FILE)
        self.assertIn("can't replace output", opts["air"]["rationale"])
        self.assertTrue(MitigationScorer.comparable(list(opts.values())))

    def test_late_options_say_why_they_do_not_help(self) -> None:
        nodes = _nodes()
        by_key = {n.key: n for n in nodes}
        by_key["cmp_mcu"].attributes.update(daily_usage=2000, unit_cost=4.5, restock_lead_days=40)
        risk = self._risk(6_600_000, duration=30)
        stock = {o["id"]: o for o in ScenarioService().generate(risk, nodes, _edges())}["inventory"]
        self.assertEqual(stock["risk_reduction"], "0%")
        self.assertIn("after the 30-day disruption ends", stock["rationale"])

    def test_air_freight_is_priced_for_logistics_disruptions(self) -> None:
        air = self._priced("Taiwan Port Congestion")["air"]
        # 18 uncovered days x $3,000/day, flown in by day 3.
        self.assertEqual((air["cost"], air["recovery"], air["risk_reduction"]), ("$54K", "3 days", "100%"))

    def test_model_numbers_are_dropped(self) -> None:
        reply = ('{"scenarios": [{"id": "a", "name": "Expedite", "risk_reduction": 0.4, '
                 '"cost": 250000, "recovery_weeks": 3, "financial_impact": -900000}, '
                 '{"id": "b", "name": "Do nothing"}]}')
        svc = ScenarioService()
        with patch.object(type(ai_client), "live", new_callable=PropertyMock, return_value=True), \
                patch.object(ai_client, "_chat", return_value=reply), \
                patch.object(svc.rag, "available", return_value=False):  # no model download
            out = svc.generate(self._risk(6_600_000), _nodes(), _edges())
        self.assertEqual([o["id"] for o in out], ["none", "a"])  # model's "do nothing" dropped
        self.assertEqual(out[1]["source"], "ai_rag")
        for field in ("risk_reduction", "cost", "recovery", "financial"):
            self.assertEqual(out[1][field], NOT_ON_FILE)

    def test_options_without_comparable_figures_are_not_ranked(self) -> None:
        options = ScenarioService().generate(self._risk(0.0), _nodes(), _edges())
        self.assertFalse(MitigationScorer.comparable(options))
        ranked = MitigationScorer().rank(options, "cost")
        self.assertEqual([o["id"] for o in ranked], [o["id"] for o in options])
        self.assertTrue(all(o["score"] == 0 and o["rank"] == 0 for o in ranked))

    def test_only_fully_priced_options_are_ranked(self) -> None:
        scenarios = [
            {"id": "a", "risk_reduction": "40%", "cost": NOT_ON_FILE, "recovery": "3 weeks",
             "financial": "-$1.0M"},
            {"id": "b", "risk_reduction": "60%", "cost": "$100K", "recovery": "14 days",
             "financial": "-$400K"},
            {"id": "c", "risk_reduction": "20%", "cost": "$50K", "recovery": "21 days",
             "financial": "-$900K"},
        ]
        self.assertTrue(MitigationScorer.comparable(scenarios))
        ranked = MitigationScorer().rank(scenarios, "risk")
        self.assertEqual([(o["id"], o["rank"]) for o in ranked], [("b", 1), ("c", 2), ("a", 0)])
        self.assertEqual(ranked[2]["score"], 0)

    def test_recommendations_cannot_invent_figures(self) -> None:
        from app.services.recommendations import _known_figures_only

        allowed = {"$0", "0%", NOT_ON_FILE}
        self.assertEqual(_known_figures_only("Cuts exposure by 40%", allowed), NOT_ON_FILE)
        self.assertEqual(_known_figures_only("About $120K", allowed), NOT_ON_FILE)
        self.assertEqual(_known_figures_only("Protect key accounts", allowed), "Protect key accounts")
        self.assertEqual(_known_figures_only("$0", allowed), "$0")


class WrittenOutputTests(_Offline):
    def test_executive_email_does_not_quote_zero_dollars(self) -> None:
        risk = Risk(id=9, company_id=CO, title="Taiwan Earthquake — TSMC", supplier="TSMC",
                    severity=Severity.HIGH, score=80, revenue_at_risk=0.0, factors=[],
                    impact=[{"label": "Revenue at Risk", "value": NOT_ON_FILE}], chain=[])
        subject, body = EmailService().generate(risk, "executive")
        self.assertNotIn("$0", body)
        self.assertIn("not on file", body)


if __name__ == "__main__":
    unittest.main()
