"""Scenario generation must never be reachable without a signed-in company.

Risk ids are sequential, so any unauthenticated route that takes a risk id
exposes every tenant's supply chain and lets anyone trigger paid LLM calls.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient

from app.main import app


class ScenarioRoutesRequireAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        # No context manager: the lifespan (DB init, seeding, pollers) stays off.
        self.client = TestClient(app)

    def test_debug_scenario_route_is_gone(self) -> None:
        paths = {getattr(route, "path", "") for route in app.routes}
        self.assertNotIn("/debug/scenario/{risk_id}", paths)
        self.assertEqual(self.client.get("/debug/scenario/1").status_code, 404)

    def test_scenarios_endpoint_rejects_anonymous_requests(self) -> None:
        response = self.client.get("/api/v1/scenarios/1")
        self.assertIn(response.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
