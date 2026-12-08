"""Accuracy regression tests for the risk pipeline.

Built from the December 2026 accuracy audit. A realistic test company (a
medical-device maker with four suppliers) is run through the REAL services,
offline, and each test pins behaviour a business relies on: an alert reaches
the right supplier, money-at-risk comes from the company's own revenue, the
mitigation model is told true facts, and nothing is invented.
"""
from __future__ import annotations

import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import PropertyMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.geography import canonical, resolve_country
from app.models.entities import (
    Company, Edge, EdgeType, Event, NewsItem, Node, NodeType, Risk, Severity,
)
from app.services.agents.relevance import RelevanceAgent, build_profile
from app.services.agents.verifier import VerifierAgent
from app.services.ai.adapter import ai_client
from app.services.digital_twin import TwinGraph
from app.services.event_extraction import EventExtractionService
from app.services.impact import NOT_ON_FILE, ImpactService
from app.services.matching import MatchingService
from app.services.risk_scoring import RiskScoringService
from app.services.scenario import ScenarioService, _parse_pct

CO = 1
S, C, P, F, U = (NodeType.SUPPLIER, NodeType.COMPONENT, NodeType.PRODUCT,
                 NodeType.FACTORY, NodeType.CUSTOMER)


def _node(key, typ, name, country, **attrs) -> Node:
    return Node(company_id=CO, key=key, type=typ, name=name, country=country,
                location=country, attributes=attrs)


def _nodes() -> list[Node]:
    return [
        _node("sup_shinetsu", S, "Shin-Etsu Silicon", "Japan", dependency_share=0.15, alt_suppliers=2),
        _node("sup_tsmc", S, "TSMC", "Taiwan", dependency_share=0.55, alt_suppliers=0),
        _node("sup_bosch", S, "Bosch Sensortec", "Germany", dependency_share=0.20, alt_suppliers=1),
        _node("sup_albemarle", S, "Albemarle Lithium", "Chile", dependency_share=0.10, alt_suppliers=1),
        _node("cmp_wafer", C, "Silicon Wafer", "Japan", coverage_days=30),
        _node("cmp_mcu", C, "Microcontroller", "Taiwan", coverage_days=12),
        _node("cmp_sensor", C, "MEMS Pressure Sensor", "Germany", coverage_days=20),
        _node("cmp_battery", C, "Lithium Battery Cell", "Chile", coverage_days=25),
        _node("prd_monitor", P, "Patient Monitor X1", "USA", monthly_revenue=8_000_000),
        _node("prd_pump", P, "Infusion Pump P3", "USA", monthly_revenue=4_000_000),
        _node("fac_reno", F, "Reno Assembly Plant", "USA"),
        _node("cus_hosp", U, "Hospital Network Orders", "USA"),
    ]


SUPPLIES = {"sup_shinetsu": "cmp_wafer", "sup_tsmc": "cmp_mcu",
            "sup_bosch": "cmp_sensor", "sup_albemarle": "cmp_battery"}


def _edges() -> list[Edge]:
    def e(s, t, typ):
        return Edge(company_id=CO, source_key=s, target_key=t, type=typ)

    out = [e(s, c, EdgeType.SUPPLIES) for s, c in SUPPLIES.items()]
    for p in ("prd_monitor", "prd_pump"):
        out += [e(p, c, EdgeType.REQUIRES) for c in ("cmp_wafer", "cmp_mcu", "cmp_sensor", "cmp_battery")]
        out.append(e("fac_reno", p, EdgeType.PRODUCES))
    out.append(e("fac_reno", "cus_hosp", EdgeType.DELIVERS))
    return out


def _graph(nodes=None, edges=None) -> TwinGraph:
    nodes = nodes if nodes is not None else _nodes()
    g = TwinGraph(nodes={n.key: n for n in nodes})
    for edge in edges if edges is not None else _edges():
        g.out_edges[edge.source_key].append(edge)
        g.in_edges[edge.target_key].append(edge)
    return g


def _event(country, etype="earthquake", severity=Severity.CRITICAL) -> Event:
    return Event(type=etype, country=country, location=country, severity=severity, confidence=0.7)


def _memory_db():
    import app.models.entities  # noqa: F401 — register tables

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    return engine


class _Offline(unittest.TestCase):
    """Every test runs with no LLM, so results are deterministic."""

    def setUp(self) -> None:
        patcher = patch.object(ai_client, "_client", None)
        patcher.start()
        self.addCleanup(patcher.stop)


# --------------------------------------------------------------------------
class CountryResolutionTests(_Offline):
    def test_event_country_is_where_it_happened(self) -> None:
        cases = {
            "US tariffs hit Canadian lumber mills in Toronto": "Canada",
            "Flooding in Germany shuts chemical plant; China demand weakens": "Germany",
            "Japanese buyers scramble as strike closes Rotterdam port": "Netherlands",
            "Magnitude 7.8 earthquake strikes Chile copper mines": "Chile",
            "Floods in Pakistan halt textile exports": "Pakistan",
            "Fire at Albemarle lithium refinery in Antofagasta, Chile": "Chile",
        }
        for text, country in cases.items():
            self.assertEqual(resolve_country(text), country, text)

    def test_ai_style_country_strings_canonicalise(self) -> None:
        cases = {
            "Toronto, Canada": "Canada",
            "People's Republic of China": "China",
            "Republic of Chile": "Chile",
            "Taiwan (ROC)": "Taiwan",
            "United States": "USA",
        }
        for raw, country in cases.items():
            self.assertEqual(canonical(raw), country, raw)
        self.assertEqual(canonical("Atlantis"), "Atlantis")  # unknown: unchanged, not guessed


# --------------------------------------------------------------------------
class MatchingTests(_Offline):
    def test_events_with_no_evidence_bind_to_no_one(self) -> None:
        g = _graph()
        for country in ("Peru", "Nigeria", "Global", ""):
            self.assertIsNone(
                MatchingService().match(_event(country), g, text=f"Earthquake in {country}"),
                f"event in {country!r} must not bind to a supplier",
            )

    def test_named_supplier_beats_geography(self) -> None:
        g = _graph()
        text = "Fire at Albemarle lithium refinery in Antofagasta, Chile"
        m = MatchingService().match(_event("Chile", "factory_fire"), g, text=text)
        self.assertEqual(m.supplier.key, "sup_albemarle")

    def test_component_named_without_country(self) -> None:
        g = _graph()
        text = "Lithium shortage deepens as battery cell prices surge 40%"
        m = MatchingService().match(_event("", "commodity_price"), g, text=text)
        self.assertEqual(m.supplier.key, "sup_albemarle")

    def test_relevance_agent_named_assets_are_used(self) -> None:
        g = _graph()
        m = MatchingService().match(_event(""), g, text="Plant outage", named_assets=["Bosch Sensortec"])
        self.assertEqual(m.supplier.key, "sup_bosch")

    def test_end_to_end_attribution_on_labelled_headlines(self) -> None:
        self._attribute(_graph())

    def test_attribution_on_a_legacy_all_to_all_twin(self) -> None:
        # Twins uploaded before the "supplies" column wired every supplier to
        # every component. Those guessed links must not decide attribution.
        edges = [e for e in _edges() if e.type != EdgeType.SUPPLIES]
        edges += [Edge(company_id=CO, source_key=s, target_key=c, type=EdgeType.SUPPLIES)
                  for s in SUPPLIES for c in SUPPLIES.values()]
        self._attribute(_graph(edges=edges))

    def _attribute(self, g: TwinGraph) -> None:
        cases = [
            ("Magnitude 7.1 earthquake strikes Hsinchu, TSMC halts some fab lines", "Reuters", "sup_tsmc"),
            ("Strike at Bosch plant in Reutlingen halts sensor production in Germany", "Reuters", "sup_bosch"),
            ("Chile copper and lithium mines shut after 7.8 earthquake", "Reuters", "sup_albemarle"),
            ("Japan tightens export controls on semiconductor materials including silicon wafers", "Nikkei", "sup_shinetsu"),
            ("Typhoon forces Kaohsiung port closure as Taiwan shipping halted", "gCaptain", "sup_tsmc"),
            ("Lithium shortage deepens as battery cell prices surge 40%", "Bloomberg", "sup_albemarle"),
            ("Fire at Albemarle lithium refinery in Antofagasta, Chile", "Reuters", "sup_albemarle"),
            ("US tariffs on Taiwanese chips announced, microcontroller imports hit", "Reuters", "sup_tsmc"),
        ]
        profile = build_profile(g, "Japan, Taiwan, Germany, Chile, USA")
        for i, (title, source, want) in enumerate(cases, 1):
            news = NewsItem(id=i, source=source, title=title, body="")
            self.assertTrue(VerifierAgent().verify(news).passed, title)
            verdict = RelevanceAgent().assess(news, profile)
            self.assertTrue(verdict.relevant, title)
            event = EventExtractionService().extract(news)
            m = MatchingService().match(event, g, text=title, named_assets=verdict.matched)
            self.assertIsNotNone(m, title)
            self.assertEqual(m.supplier.key, want, title)


# --------------------------------------------------------------------------
class RelevanceTests(_Offline):
    def test_relevance_on_labelled_headlines(self) -> None:
        relevant = [
            "Magnitude 7.1 earthquake strikes Hsinchu, TSMC halts some fab lines",
            "Strike at Bosch plant in Reutlingen halts sensor production in Germany",
            "Chile copper and lithium mines shut after 7.8 earthquake",
            "Japan tightens export controls on semiconductor materials including silicon wafers",
            "Typhoon forces Kaohsiung port closure as Taiwan shipping halted",
            "Lithium shortage deepens as battery cell prices surge 40%",
            "Fire at Albemarle lithium refinery in Antofagasta, Chile",
            "US tariffs on Taiwanese chips announced, microcontroller imports hit",
        ]
        irrelevant = [
            "Japan's central bank holds interest rates steady",
            "Taiwan's new tourism campaign draws record visitors",
            "Earthquake shakes Peru, no damage reported",
            "Germany wins football friendly against France 2-1",
            "Hundreds of tourists rescued after floods in Chile's south",
            "Air Canada pilots strike disrupts 2,000 summer flights",
            "Vietnam garment factory strike enters second week",
            "Brazil coffee prices surge 30% on drought",
            "Chile beats Peru 3-0 in World Cup qualifier",
            "Bosch unveils new e-bike motor at Eurobike 2026",
            "TSMC reports record quarterly profit of $9.2bn",
            "Shin-Etsu CEO says long-term silicon demand remains strong",
        ]
        profile = build_profile(_graph(), "Japan, Taiwan, Germany, Chile, USA")

        def alerted(title: str) -> bool:
            return RelevanceAgent().assess(NewsItem(id=1, source="Reuters", title=title, body=""), profile).relevant

        missed = [t for t in relevant if not alerted(t)]
        false_alarms = [t for t in irrelevant if alerted(t)]
        self.assertEqual(missed, [], "relevant stories dropped")
        self.assertEqual(false_alarms, [], "irrelevant stories alerted")


# --------------------------------------------------------------------------
class ImpactTests(_Offline):
    def test_cascade_reaches_the_products_a_supplier_feeds(self) -> None:
        g = _graph()
        cascade = g.cascade("sup_tsmc")
        self.assertIn("prd_monitor", cascade)
        self.assertIn("prd_pump", cascade)
        self.assertIn("cus_hosp", cascade)

    def test_revenue_at_risk_uses_the_company_revenue(self) -> None:
        g = _graph()
        m = MatchingService().match(_event("Taiwan"), g, text="Earthquake in Taiwan, TSMC")
        tiles, revenue = ImpactService().predict(m, g, score=70)
        self.assertAlmostEqual(revenue, 12_000_000 * 0.55 * 0.70)
        self.assertEqual(dict((t["label"], t["value"]) for t in tiles)["Revenue at Risk"], "$4.6M")

    def test_unknown_revenue_is_reported_not_invented(self) -> None:
        nodes = _nodes()
        for n in nodes:
            n.attributes.pop("monthly_revenue", None)
        g = _graph(nodes)
        m = MatchingService().match(_event("Taiwan"), g, text="TSMC")
        tiles, revenue = ImpactService().predict(m, g, score=70)
        self.assertEqual(revenue, 0.0)
        self.assertEqual(dict((t["label"], t["value"]) for t in tiles)["Revenue at Risk"], NOT_ON_FILE)

    def test_coverage_comes_from_what_the_supplier_supplies(self) -> None:
        g = _graph()
        m = MatchingService().match(_event("Taiwan"), g, text="TSMC")
        self.assertEqual(ImpactService()._coverage_days(m, g), 12)  # microcontroller, not wafer

    def test_missing_scoring_inputs_lower_confidence(self) -> None:
        full = RiskScoringService().score(_event("Taiwan"), _nodes()[1], coverage_days=12)
        bare = RiskScoringService().score(_event("Taiwan"), _node("x", S, "X", "Taiwan"), coverage_days=None)
        self.assertLess(bare.confidence, full.confidence)


# --------------------------------------------------------------------------
class ScenarioContextTests(_Offline):
    def _risk(self, supplier: Node, chain0: str) -> Risk:
        sc = RiskScoringService().score(_event(supplier.country), supplier, coverage_days=12)
        return Risk(company_id=CO, title="t", supplier=supplier.name, severity=sc.severity,
                    score=sc.score, factors=sc.factors, impact=[],
                    chain=[chain0, f"Supplier: {supplier.name}"], revenue_at_risk=1_000_000)

    def test_mitigation_model_is_told_the_true_alternates(self) -> None:
        nodes, edges = _nodes(), _edges()
        by_key = {n.key: n for n in nodes}
        for key, alts in (("sup_tsmc", 0), ("sup_bosch", 1), ("sup_shinetsu", 2)):
            sup = by_key[key]
            ctx = ScenarioService()._build_context(self._risk(sup, f"{sup.country} Earthquake"), nodes, edges)
            self.assertEqual(ctx["supplier_attrs"]["alt_suppliers"], alts, sup.name)
            # Without the twin, the factor is inverted back to the same count.
            ctx = ScenarioService()._build_context(self._risk(sup, f"{sup.country} Earthquake"))
            self.assertEqual(ctx["supplier_attrs"]["alt_suppliers"], alts, sup.name)

    def test_country_label_is_a_country(self) -> None:
        svc = ScenarioService()
        ukraine = Risk(company_id=CO, title="t", supplier="Kyiv Metals", chain=["Ukraine Conflict"])
        self.assertEqual(svc._infer_event_country(ukraine), "Ukraine")
        bosch = Risk(company_id=CO, title="t", supplier="Bosch Sensortec", chain=["Global Earthquake"])
        self.assertEqual(svc._infer_event_country(bosch, "Germany"), "Germany")
        self.assertEqual(svc._infer_event_country(bosch), "Unknown")

    def test_event_type_read_from_the_chain(self) -> None:
        r = Risk(company_id=CO, title="Taiwan Port Congestion — TSMC", supplier="TSMC",
                 chain=["Taiwan Port Congestion"])
        self.assertEqual(ScenarioService()._infer_event_type(r), "port_congestion")

    def test_ai_percentages_are_normalised_and_clamped(self) -> None:
        self.assertAlmostEqual(_parse_pct(0.64), 0.64)
        self.assertAlmostEqual(_parse_pct(64), 0.64)
        self.assertAlmostEqual(_parse_pct("64%"), 0.64)
        self.assertAlmostEqual(_parse_pct(150), 0.95)
        self.assertEqual(_parse_pct(-0.2), 0.0)

    def test_ai_scenarios_are_validated(self) -> None:
        reply = ('{"scenarios": ['
                 '{"id": "a", "name": "Qualify second fab", "risk_reduction": 64, "cost": 250000,'
                 ' "recovery_weeks": "6 weeks", "financial_impact": -400000, "rationale": "r"},'
                 '{"id": "b", "risk_reduction": 0.3}]}')
        nodes, edges = _nodes(), _edges()
        risk = self._risk({n.key: n for n in nodes}["sup_tsmc"], "Taiwan Earthquake")
        with patch.object(type(ai_client), "live", new_callable=PropertyMock, return_value=True), \
                patch.object(ai_client, "_chat", return_value=reply):
            svc = ScenarioService()
            with patch.object(svc.rag, "available", return_value=False):
                out = svc.generate(risk, nodes, edges)
        self.assertEqual(len(out), 1)  # the nameless scenario is dropped
        self.assertEqual(out[0]["risk_reduction"], "64%")
        self.assertEqual(out[0]["recovery"], "6 weeks")

    def test_prompt_labels_rag_as_company_records(self) -> None:
        nodes, edges = _nodes(), _edges()
        risk = self._risk({n.key: n for n in nodes}["sup_tsmc"], "Taiwan Earthquake")
        svc = ScenarioService()
        prompt = svc._build_ai_prompt(svc._build_context(risk, nodes, edges), "")
        self.assertIn("THIS COMPANY'S OWN RECORDS", prompt)
        self.assertNotIn("case studies, best practices", prompt)
        self.assertIn("Qualified Alternative Suppliers: 0", prompt)


# --------------------------------------------------------------------------
class AiAssessmentGuardTests(_Offline):
    def _run(self, data: dict, revenue: float):
        from app.services.pipeline import IntelligencePipeline

        g = _graph()
        m = MatchingService().match(_event("Taiwan"), g, text="TSMC")
        factors = [{"label": "Event Severity", "value": 92}, {"label": "Alternative Suppliers", "value": 100}]
        tiles = [{"label": "Revenue at Risk", "value": "x"}]
        with patch.object(type(ai_client), "live", new_callable=PropertyMock, return_value=True), \
                patch.object(ai_client, "assess_risk", return_value=data):
            return IntelligencePipeline._ai_assess(
                object.__new__(IntelligencePipeline), _event("Taiwan"), m,
                70, Severity.HIGH, 0.7, revenue, factors, tiles,
            )

    def test_model_cannot_invent_revenue_or_rename_factors(self) -> None:
        out = self._run({"revenue_at_risk": 9_000_000,
                         "factors": [{"label": "Supplier Alternatives", "value": 5},
                                     {"label": "Event Severity", "value": 80}]}, revenue=0.0)
        _, _, _, revenue, factors, _ = out
        self.assertEqual(revenue, 0.0)
        self.assertEqual([f["label"] for f in factors], ["Event Severity", "Alternative Suppliers"])
        self.assertEqual(factors[0]["value"], 80)

    def test_model_revenue_is_bounded_by_the_baseline(self) -> None:
        _, _, _, revenue, _, tiles = self._run({"revenue_at_risk": 50_000_000}, revenue=4_000_000)
        self.assertEqual(revenue, 4_000_000)
        _, _, _, revenue, _, tiles = self._run({"revenue_at_risk": 5_000_000}, revenue=4_000_000)
        self.assertEqual(revenue, 5_000_000)
        self.assertEqual(tiles[0]["value"], "$5.0M")


# --------------------------------------------------------------------------
class VerifierAndSeverityTests(_Offline):
    def test_trusted_sources_match_whole_names(self) -> None:
        def passed(source: str) -> bool:
            news = NewsItem(id=1, source=source, title="Port closed after storm", body="No details.")
            return VerifierAgent()._heuristic(news).passed

        for source in ("Reuters", "AP News", "FT.com", "Bloomberg"):
            self.assertTrue(passed(source), source)
        for source in ("Japan Today", "Craft Brewing News", "rap-gossip.blogspot",
                       "Swift Daily", "Apex Celebrity Wire"):
            self.assertFalse(passed(source), source)

    def test_severity_follows_the_story(self) -> None:
        def severity(title: str) -> Severity:
            return EventExtractionService().extract(NewsItem(id=1, source="Reuters", title=title, body="")).severity

        self.assertEqual(severity("Minor 3.1 magnitude tremor felt in Taipei, no damage reported"), Severity.LOW)
        self.assertEqual(
            severity("Magnitude 7.6 earthquake devastates Hsinchu science park, fabs evacuated"),
            Severity.CRITICAL,
        )


# --------------------------------------------------------------------------
class DuplicateSuppressionTests(_Offline):
    def setUp(self) -> None:
        super().setUp()
        self.engine = _memory_db()
        self.session = Session(self.engine)
        self.addCleanup(self.session.close)
        self.session.add(Company(id=CO, name="Northfield"))
        self.session.commit()

    def _risk(self, country: str, age_days: int) -> None:
        event = Event(type="earthquake", country=country)
        self.session.add(event)
        self.session.commit()
        self.session.refresh(event)
        self.session.add(Risk(company_id=CO, event_id=event.id, title=f"{country} Earthquake — TSMC",
                              supplier="TSMC",
                              created_at=datetime.now(timezone.utc) - timedelta(days=age_days)))
        self.session.commit()

    def test_same_event_within_window_is_a_duplicate(self) -> None:
        from app.repositories import RiskRepository

        self._risk("Taiwan", age_days=1)
        repo = RiskRepository(self.session)
        self.assertTrue(repo.recent_duplicate(CO, "TSMC", "earthquake", "Taiwan"))
        self.assertFalse(repo.recent_duplicate(CO, "TSMC", "earthquake", "Japan"))
        self.assertFalse(repo.recent_duplicate(CO, "TSMC", "strike", "Taiwan"))

    def test_a_new_event_a_year_later_is_not_suppressed(self) -> None:
        from app.repositories import RiskRepository

        self._risk("Taiwan", age_days=365)
        self.assertFalse(RiskRepository(self.session).recent_duplicate(CO, "TSMC", "earthquake", "Taiwan"))


# --------------------------------------------------------------------------
_CSV = """key,type,name,country,dependency_share,alt_suppliers,coverage_days,monthly_revenue,supplies,requires,produces
sup_tsmc,supplier,TSMC,Taiwan,0.55,0,,,cmp_mcu,,
sup_bosch,supplier,Bosch Sensortec,Germany,0.20,1,,,cmp_sensor;cmp_missing,,
cmp_mcu,component,Microcontroller,Taiwan,,,12,,,,
cmp_sensor,component,MEMS Pressure Sensor,Germany,,,20,,,,
prd_monitor,product,Patient Monitor X1,USA,,,,8000000,,cmp_mcu;cmp_sensor,
fac_reno,factory,Reno Assembly Plant,USA,,,,,,,prd_monitor
"""


class OnboardingTests(_Offline):
    """Onboarding + CSV upload through the real API routes, on an in-memory DB."""

    def setUp(self) -> None:
        super().setUp()
        from fastapi.testclient import TestClient

        from app.api import deps
        from app.api.routers import company as company_router
        from app.db.session import get_session
        from app.main import app
        from app.models.entities import User

        self.engine = _memory_db()
        with Session(self.engine) as s:
            s.add(User(id=1, email="owner@example.test", hashed_password="x"))
            s.commit()

        def session_override():
            with Session(self.engine) as s:
                yield s

        def user_override():
            with Session(self.engine) as s:
                return s.get(User, 1)

        def company_override():
            with Session(self.engine) as s:
                return s.get(User, 1).company_id

        app.dependency_overrides[get_session] = session_override
        app.dependency_overrides[deps.get_current_user] = user_override
        app.dependency_overrides[deps.get_current_company_id] = company_override
        self.addCleanup(app.dependency_overrides.clear)
        # Background work (RAG, Neo4j, risk seeding) uses the real DB: stub it.
        for name in ("_sync_graph_store", "_seed_risks_from_recent_news", "get_company_rag"):
            p = patch.object(company_router, name)
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(app)

    def _onboard(self, has_csv: bool):
        return self.client.post("/api/v1/company/onboarding", json={
            "company_name": "Northfield", "countries": "Taiwan, Germany",
            "primary_products": "Patient Monitor X1", "has_csv": has_csv,
        })

    def _upload(self):
        return self.client.post("/api/v1/company/twin/upload",
                                files={"file": ("twin.csv", io.BytesIO(_CSV.encode()), "text/csv")})

    def _nodes(self):
        from app.repositories import TwinRepository

        with Session(self.engine) as s:
            return TwinRepository(s).nodes(1), TwinRepository(s).edges(1)

    def test_csv_onboarding_builds_no_placeholder_twin(self) -> None:
        self.assertEqual(self._onboard(has_csv=True).status_code, 200)
        self.assertEqual(self._nodes()[0], [])
        body = self._upload().json()
        nodes, edges = self._nodes()
        self.assertFalse(any(n.attributes.get("placeholder") for n in nodes))
        supplies = {(e.source_key, e.target_key) for e in edges if e.type == EdgeType.SUPPLIES}
        self.assertEqual(supplies, {("sup_tsmc", "cmp_mcu"), ("sup_bosch", "cmp_sensor")})
        self.assertIn("sup_bosch.supplies: unknown key 'cmp_missing'", body["problems"])

    def test_upload_replaces_an_existing_placeholder_twin(self) -> None:
        self._onboard(has_csv=False)
        nodes, _ = self._nodes()
        self.assertTrue(nodes and all(n.attributes.get("placeholder") for n in nodes))
        for n in nodes:  # placeholders carry no invented numbers
            for field in ("monthly_revenue", "dependency_share", "coverage_days", "alt_suppliers"):
                self.assertNotIn(field, n.attributes, f"{n.key}.{field}")
        body = self._upload().json()
        nodes, _ = self._nodes()
        self.assertGreater(body["placeholders_removed"], 0)
        self.assertEqual({n.key for n in nodes},
                         {"sup_tsmc", "sup_bosch", "cmp_mcu", "cmp_sensor", "prd_monitor", "fac_reno"})

    def test_data_quality_reflects_what_is_on_file(self) -> None:
        # A profile-only (placeholder) twin has no supplier facts on file.
        self.assertEqual(self._onboard(has_csv=False).json()["data_quality_score"], 0)
        # The CSV gives every fact the engine uses, with stated supply links.
        self.assertEqual(self._upload().json()["data_quality_score"], 100)


if __name__ == "__main__":
    unittest.main()
