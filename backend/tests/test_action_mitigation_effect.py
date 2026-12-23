"""Completing a mitigation re-checks the risk against the company's data.

No reduction is assumed: a risk's figures change only when the data behind them
changed (an updated CSV with more stock or a newly qualified alternate).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlmodel import Session, select  # noqa: E402

from app.api.routers.actions import _apply_mitigation_effect  # noqa: E402
from app.api.routers.risks import _reconcile_legacy_completed_mitigations  # noqa: E402
from app.models.entities import Action, Event, Node, Risk, Severity  # noqa: E402
from app.services.digital_twin import TwinGraph  # noqa: E402
from app.services.impact import ImpactService  # noqa: E402
from app.services.matching import Match  # noqa: E402
from app.services.risk_scoring import RiskScoringService  # noqa: E402

from tests.test_risk_accuracy import CO, _Offline, _edges, _memory_db, _nodes  # noqa: E402


class CompletedMitigationTests(_Offline):
    def setUp(self) -> None:
        super().setUp()
        self.session = Session(_memory_db())
        self.addCleanup(self.session.close)
        for n in _nodes():
            self.session.add(n)
        for e in _edges():
            self.session.add(e)
        event = Event(type="earthquake", country="Taiwan", location="Taiwan",
                      severity=Severity.CRITICAL, confidence=0.8, duration_days=30)
        self.session.add(event)
        self.session.commit()
        self.session.refresh(event)

        # Build the risk exactly as the pipeline does, from the twin.
        nodes = list(self.session.exec(select(Node)))
        graph = TwinGraph(nodes={n.key: n for n in nodes})
        for e in _edges():
            graph.out_edges[e.source_key].append(e)
            graph.in_edges[e.target_key].append(e)
        tsmc = graph.nodes["sup_tsmc"]
        match = Match(tsmc, 1.0, graph.cascade(tsmc.key))
        impact = ImpactService()
        scored = RiskScoringService().score(event, tsmc, coverage_days=impact._coverage_days(match, graph))
        tiles, revenue = impact.predict(match, graph, scored.score, duration_days=30)
        self.risk = Risk(company_id=CO, event_id=event.id, title="Taiwan Earthquake — TSMC",
                         supplier="TSMC", severity=scored.severity, score=scored.score,
                         confidence=scored.confidence, factors=scored.factors, impact=tiles,
                         revenue_at_risk=revenue, reasoning="r",
                         scenarios=[{"id": "none"}])
        self.session.add(self.risk)
        self.session.commit()
        self.session.refresh(self.risk)

    def _complete(self, action_id: int = 11) -> Action:
        action = Action(id=action_id, company_id=CO, risk_id=self.risk.id,
                        title="Increase Safety Stock — Taiwan Earthquake — TSMC",
                        estimated_benefit="50% risk reduction")
        _apply_mitigation_effect(self.session, action)
        self.session.refresh(self.risk)
        return action

    def test_unchanged_data_means_unchanged_figures(self) -> None:
        before = (self.risk.score, list(self.risk.factors), list(self.risk.impact), self.risk.revenue_at_risk)
        action = self._complete()
        # The action's claimed "50% risk reduction" is not applied.
        self.assertEqual(
            (self.risk.score, self.risk.factors, self.risk.impact, self.risk.revenue_at_risk), before
        )
        self.assertEqual(self.risk.mitigation_action_ids, [action.id])
        self.assertIn("hasn't changed", self.risk.reasoning)

    def test_updated_data_rescores_the_risk(self) -> None:
        old_score = self.risk.score
        mcu = self.session.exec(select(Node).where(Node.key == "cmp_mcu")).one()
        mcu.attributes = {**mcu.attributes, "coverage_days": 45}
        tsmc = self.session.exec(select(Node).where(Node.key == "sup_tsmc")).one()
        tsmc.attributes = {**tsmc.attributes, "alt_suppliers": 2}
        self.session.add_all([mcu, tsmc])
        self.session.commit()

        self._complete()
        tiles = {t["label"]: t["value"] for t in self.risk.impact}
        self.assertEqual(tiles["Inventory Coverage"], "45 days")
        self.assertEqual(tiles["Production Delay"], "None: stock covers it")
        self.assertLess(self.risk.score, old_score)
        self.assertEqual(self.risk.scenarios, [])  # options rebuilt from the new figures
        self.assertIn(f"score {old_score}→{self.risk.score}", self.risk.reasoning)

    def test_legacy_completion_is_only_recorded(self) -> None:
        before = (self.risk.score, list(self.risk.impact))
        action = Action(id=12, company_id=CO, risk_id=self.risk.id, title="Old action",
                        estimated_benefit="50% risk reduction")
        _reconcile_legacy_completed_mitigations(self.session, self.risk, [action])
        self.session.refresh(self.risk)
        self.assertEqual((self.risk.score, self.risk.impact), before)
        self.assertEqual(self.risk.mitigation_action_ids, [12])


if __name__ == "__main__":
    unittest.main()
