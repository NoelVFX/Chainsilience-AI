"""Company onboarding + Digital Twin endpoints."""
from __future__ import annotations

import csv
import io
import threading

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile, status
from sqlmodel import Session

from app.api.deps import get_current_company_id, get_current_user
from app.db.session import get_session
from app.models.entities import Company, Node, NodeType, User
from app.repositories import (
    ActionRepository,
    CompanyRepository,
    EmailDraftRepository,
    FeedbackRepository,
    RiskRepository,
    TwinRepository,
    UserRepository,
)
from app.schemas.domain import CompanyResponse, OnboardingRequest
from app.services.digital_twin import DigitalTwinService
from app.services.rag_company import get_company_rag
from app.services.twin_builder import RELATION_COLUMNS, TwinBuilder, data_quality, is_placeholder

router = APIRouter(prefix="/company", tags=["company"])


@router.post("/onboarding", response_model=CompanyResponse)
def onboarding(
    payload: OnboardingRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> CompanyResponse:
    """Create/attach the caller's company and build a working Digital Twin.

    A brand-new company is bootstrapped into a coherent, connected twin from its
    profile. Risks are NOT fabricated — the dashboard populates from real scraped
    news via the pipeline/poller. Re-onboarding with a changed profile rebuilds
    the twin so its supplier countries follow the new profile (no stale geography).
    """
    companies = CompanyRepository(session)
    if user.company_id:
        company = companies.get(user.company_id)
        company.name = payload.company_name
    else:
        company = Company(name=payload.company_name)

    prev_countries = company.countries or ""
    prev_products = company.primary_products or ""

    company.industry = payload.industry
    company.countries = payload.countries
    company.risk_tolerance = payload.risk_tolerance
    company.primary_products = payload.primary_products
    company = companies.update(company)

    if not user.company_id:
        user.company_id = company.id
        UserRepository(session).add(user)

    # When the client is about to upload the company's CSV, don't build a
    # placeholder twin first: risks would be generated against invented
    # suppliers before the real ones arrive. The upload builds the twin and
    # starts risk generation itself.
    if payload.has_csv:
        _refresh_data_quality(session, company.id)
        return CompanyResponse.model_validate(companies.get(company.id))

    # First-time: bootstrap a placeholder twin. Re-onboarding with a changed
    # country/product profile: rebuild it so the twin's asset geography reflects
    # the new profile (and stale suppliers/risks from the old countries are
    # cleared) — otherwise relevance would keep matching news for countries the
    # user no longer operates in.
    twin_repo = TwinRepository(session)
    if not twin_repo.nodes(company.id):
        TwinBuilder(session).bootstrap_from_profile(company)
    elif payload.countries != prev_countries or payload.primary_products != prev_products:
        _rebuild_twin(session, company)
    _refresh_data_quality(session, company.id)

    # Index the freshly-built company data for RAG (best-effort, off the request).
    background_tasks.add_task(get_company_rag().reindex, company.id)
    # Mirror the twin into the Neo4j knowledge graph (no-op if not configured).
    background_tasks.add_task(_sync_graph_store, company.id)
    # Generate risks from the recent already-stored news so the dashboard is
    # populated immediately, instead of waiting for the next fresh article.
    background_tasks.add_task(_seed_risks_from_recent_news, company.id, force=True)

    return CompanyResponse.model_validate(companies.get(company.id))


@router.post("/rebuild", response_model=CompanyResponse)
def rebuild_company(
    payload: OnboardingRequest,
    background_tasks: BackgroundTasks,
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> CompanyResponse:
    """Update the company profile and refresh its risks.

    The "update my company data" action: it saves the edited profile, clears the
    company's risks + actions, and re-creates the Neo4j knowledge graph. No
    synthetic risks are seeded — risks come only from real scraped news.

    * ``has_csv``: a CSV upload follows and replaces the twin itself, so only
      the profile is saved here.
    * A twin built from an uploaded CSV is kept: the profile no longer defines
      the supply chain, so rebuilding from it would throw the real data away.
    * A placeholder twin (no CSV yet) is rebuilt from the new profile.
    """
    companies = CompanyRepository(session)
    company = companies.get(company_id)
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Company not found")

    company.name = payload.company_name
    company.industry = payload.industry
    company.countries = payload.countries
    company.risk_tolerance = payload.risk_tolerance
    company.primary_products = payload.primary_products
    company = companies.update(company)

    if payload.has_csv:
        return CompanyResponse.model_validate(company)

    nodes = TwinRepository(session).nodes(company.id)
    if any(not is_placeholder(n) for n in nodes):
        _clear_derived(session, company.id)
    else:
        _rebuild_twin(session, company)
    _refresh_data_quality(session, company.id)
    company = companies.get(company.id)

    # Re-index RAG and re-create the Neo4j graph (best-effort, off the request).
    background_tasks.add_task(get_company_rag().reindex, company.id)
    background_tasks.add_task(_sync_graph_store, company.id)
    # Populate risks from the recent stored news for the NEW profile immediately.
    background_tasks.add_task(_seed_risks_from_recent_news, company.id, force=True)

    return CompanyResponse.model_validate(company)


@router.get("", response_model=CompanyResponse)
def get_company(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> CompanyResponse:
    company = CompanyRepository(session).get(company_id)
    if not company:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Company not found")
    return CompanyResponse.model_validate(company)


@router.post("/twin/upload")
async def upload_twin_csv(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> dict:
    """Ingest a CSV of supply-chain nodes to build the Digital Twin.

    Columns (header row, case-insensitive): ``key,type,name,country`` plus
    optional numeric attributes (dependency_share, alt_suppliers,
    coverage_days, monthly_revenue, and the mitigation figures switch_cost,
    switch_lead_days, unit_cost, daily_usage, restock_lead_days,
    air_freight_cost_per_day, air_freight_lead_days) and optional relationship columns that
    say who feeds what, each a ";"-separated list of keys:

    * ``supplies``    on supplier rows — the components (or products) it supplies
    * ``requires``    on product rows  — the components the product needs
    * ``produces``    on factory rows  — the products made there
    * ``delivers_to`` on factory rows  — the customers it ships to

    Relationships that aren't given are inferred and flagged as such.

    The file describes the whole supply chain, so it REPLACES the company's
    twin (placeholder or a previous upload) along with the risks built on it;
    risks are then regenerated from recent news. The file is checked first: a
    file the twin can't be built from is rejected and nothing changes.
    """
    raw = (await file.read()).decode("utf-8-sig", errors="ignore")
    rows, error = _parse_twin_csv(raw)
    if error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, error)

    twin = TwinRepository(session)
    builder = TwinBuilder(session)
    previous = twin.nodes(company_id)
    removed = sum(1 for n in previous if is_placeholder(n))
    # Risks point at the old suppliers by name; clear them with the old twin.
    _clear_derived(session, company_id)
    twin.clear(company_id)

    created, skipped = 0, 0
    relationships: list[tuple[str, str, str]] = []
    # Optional numeric attribute columns understood by the risk engine.
    numeric_attrs = (
        "dependency_share", "lead_time_days", "reliability", "risk", "alt_suppliers",
        "inventory", "safety_stock", "coverage_days", "monthly_revenue", "margin",
        # Mitigation costs and lead times, so the scenario simulator can price
        # its options from the company's own figures (see scenario.py).
        "switch_cost", "switch_lead_days",                       # supplier rows
        "unit_cost", "daily_usage", "restock_lead_days",          # component rows
        "air_freight_cost_per_day", "air_freight_lead_days",      # component rows
    )
    for row in rows:
        try:
            node_type = NodeType(row.get("type", "").lower())
        except ValueError:
            skipped += 1
            continue
        key = _row_key(row)
        if not key or twin.node_by_key(company_id, key):
            skipped += 1
            continue

        attributes: dict = {}
        for col in numeric_attrs:
            if row.get(col):
                try:
                    attributes[col] = float(row[col]) if "." in row[col] else int(row[col])
                except ValueError:
                    pass
        twin.add_node(
            Node(company_id=company_id, key=key, type=node_type,
                 name=row.get("name", key), country=row.get("country", ""),
                 location=row.get("country", ""), attributes=attributes)
        )
        created += 1
        for column in RELATION_COLUMNS:
            if row.get(column):
                relationships.append((key, column, row[column]))

    # Stated relationships first; then infer only the kinds that weren't given.
    stated, problems = builder.add_relationships(company_id, relationships)
    inferred = builder.autowire_edges(company_id)

    synced = _sync_profile_from_twin(session, company_id)
    dq = _refresh_data_quality(session, company_id)

    # Re-index the enriched twin for RAG (best-effort, off the request path).
    background_tasks.add_task(get_company_rag().reindex, company_id)
    # Mirror the enriched twin into the Neo4j knowledge graph (no-op if unset).
    background_tasks.add_task(_sync_graph_store, company_id)
    # Generate risks against the real twin now that it exists.
    background_tasks.add_task(_seed_risks_from_recent_news, company_id, force=True)

    return {
        "created": created,
        "skipped": skipped,
        "placeholders_removed": removed,
        "replaced_nodes": len(previous),
        "edges_created": stated + inferred,
        "edges_stated": stated,
        "edges_inferred": inferred,
        "problems": problems[:20],
        "data_quality_score": dq,
        "countries": synced["countries"],
        "primary_products": synced["primary_products"],
    }


def _sync_profile_from_twin(session: Session, company_id: int) -> dict:
    """Make the profile's countries and products match the uploaded file.

    News is only matched against the declared countries of operation, so a
    supply chain in countries the profile doesn't list would never get alerts.
    The file describes the whole supply chain, so its countries and products
    replace the declared ones (a field the file leaves empty is kept).
    """
    from app.core.geography import canonical

    companies = CompanyRepository(session)
    company = companies.get(company_id)
    nodes = TwinRepository(session).nodes(company_id)
    countries: list[str] = []
    seen: set[str] = set()
    for n in nodes:
        country = (n.country or "").strip()
        if country and country.lower() != "global" and canonical(country) not in seen:
            seen.add(canonical(country))
            countries.append(country)
    products = [n.name for n in nodes if n.type == NodeType.PRODUCT]
    if company is not None:
        if countries:
            company.countries = ", ".join(countries)
        if products:
            company.primary_products = ", ".join(products)
        companies.update(company)
    return {
        "countries": company.countries if company else "",
        "primary_products": company.primary_products if company else "",
    }


@router.get("/risk-diagnostics")
def risk_diagnostics(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> dict:
    """Read-only trace of why recent news is / isn't becoming risks.

    Runs the SAME pipeline gates (verifier → relevance → match) over the recent
    stored-news window and reports where each item stops — so a live, empty
    dashboard can be diagnosed exactly (which gate, with reasons), using the
    same AI provider as production. Creates nothing.
    """
    from app.repositories import NewsRepository
    from app.services.agents.relevance import RelevanceAgent, build_profile
    from app.services.agents.verifier import VerifierAgent
    from app.services.ai.adapter import ai_client
    from app.services.event_extraction import EventExtractionService
    from app.services.matching import MatchingService

    company = CompanyRepository(session).get(company_id)
    twin_repo = TwinRepository(session)
    graph = DigitalTwinService(twin_repo).build_graph(company_id)
    profile = build_profile(graph, (company.countries if company else "") or "")

    ver, rel, ex, m = (
        VerifierAgent(), RelevanceAgent(), EventExtractionService(), MatchingService(),
    )
    news = NewsRepository(session).latest(40)
    breakdown = {"verifier": 0, "relevance": 0, "match": 0, "would_risk": 0}
    samples: list[dict] = []
    for n in news:
        v = ver.verify(n)
        if not v.reliable:
            stage, reason = "verifier", v.reason
        else:
            r = rel.assess(n, profile)
            if not r.relevant:
                stage, reason = "relevance", r.reason
            else:
                ev = ex.extract(n)
                mt = m.match(ev, graph, text=f"{n.title}\n{n.body}", named_assets=r.matched)
                if mt is None:
                    stage, reason = "match", f"no supplier for country={ev.country!r}"
                else:
                    stage, reason = "would_risk", f"matches {mt.supplier.name}"
        breakdown[stage] += 1
        if len(samples) < 15:
            samples.append({"title": n.title[:90], "stage": stage, "reason": str(reason)[:140]})

    return {
        "company": company.name if company else None,
        "countries": company.countries if company else None,
        "asset_countries": profile.get("asset_countries", []),
        "twin_nodes": len(graph.nodes),
        "ai_provider": ai_client.provider,
        "ai_live": ai_client.live,
        "news_window": len(news),
        "existing_risks": len(RiskRepository(session).for_company(company_id)),
        "breakdown": breakdown,
        "samples": samples,
    }


@router.get("/twin/graph")
def twin_graph(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> dict:
    return DigitalTwinService(TwinRepository(session)).graph_payload(company_id)


@router.get("/twin/paths")
def twin_dependency_paths(
    start: str | None = None,
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> dict:
    """Supply-chain dependency-path mapping downstream of a node.

    Given a starting entity ``start`` (e.g. a disrupted supplier's key), returns
    every downstream dependency path to the customers/leaf nodes it feeds —
    computed in Neo4j (Cypher) when the knowledge graph is configured, with an
    in-memory graph-traversal fallback otherwise. If ``start`` is omitted, the
    first supplier in the twin is used so the endpoint is self-demonstrating.
    """
    twin_repo = TwinRepository(session)
    service = DigitalTwinService(twin_repo)

    if not start:
        suppliers = [n for n in twin_repo.nodes(company_id) if n.type == NodeType.SUPPLIER]
        if not suppliers:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No supplier nodes in twin")
        start = suppliers[0].key

    return service.dependency_paths(company_id, start)


_TEMPLATE_HINT = "Download the template from the upload box to see the expected format."


def _row_key(row: dict[str, str]) -> str:
    return row.get("key") or row.get("name", "").lower().replace(" ", "_")


def _parse_twin_csv(raw: str) -> tuple[list[dict[str, str]], str | None]:
    """Read an uploaded supply-chain CSV. Returns (rows, error message or None).

    Checks only what the twin can't be built without, so a bad file is turned
    away before the current twin is replaced: a header with ``type`` and
    ``name``, and at least one supplier row.
    """
    if not raw.strip():
        return [], f"The file is empty. {_TEMPLATE_HINT}"
    reader = csv.DictReader(io.StringIO(raw))
    headers = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
    missing = [c for c in ("type", "name") if c not in headers]
    if missing:
        return [], f"The CSV is missing the column(s): {', '.join(missing)}. {_TEMPLATE_HINT}"

    rows = [
        {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if isinstance(v, str) or v is None}
        for row in reader
    ]
    valid_types = {t.value for t in NodeType}
    usable = [r for r in rows if r.get("type", "").lower() in valid_types and _row_key(r)]
    if not usable:
        return [], (
            "No usable rows: each row needs a name and a type ("
            + ", ".join(sorted(valid_types)) + f"). {_TEMPLATE_HINT}"
        )
    if not any(r["type"].lower() == NodeType.SUPPLIER.value for r in usable):
        return [], (
            "The CSV has no supplier rows, so no disruption could be matched to your "
            f"supply chain. Add at least one row with type \"supplier\". {_TEMPLATE_HINT}"
        )
    return rows, None


def _rebuild_twin(session: Session, company: Company) -> None:
    """Clear a company's derived data and rebuild its twin from the profile.

    Deletes in FK-safe order (Postgres enforces foreign keys): feedback
    (→ actions) and email drafts (→ risks), then actions, risks, and the twin —
    then bootstraps a fresh twin from the current profile. No synthetic starter
    risks are seeded; risks come only from real scraped news via the pipeline.
    """
    _clear_derived(session, company.id)
    TwinRepository(session).clear(company.id)
    TwinBuilder(session).bootstrap_from_profile(company)


def _clear_derived(session: Session, cid: int) -> None:
    """Delete a company's risks and everything hanging off them, FK-safe."""
    FeedbackRepository(session).clear(cid)
    EmailDraftRepository(session).clear(cid)
    ActionRepository(session).clear(cid)
    RiskRepository(session).clear(cid)


def _refresh_data_quality(session: Session, company_id: int) -> int:
    """Recompute the Data Quality Score from what is actually on file."""
    twin = TwinRepository(session)
    score = data_quality(twin.nodes(company_id), twin.edges(company_id))
    companies = CompanyRepository(session)
    company = companies.get(company_id)
    if company is not None and company.data_quality_score != score:
        company.data_quality_score = score
        companies.update(company)
    return score


def _sync_graph_store(company_id: int) -> None:
    """Background task: mirror a company's twin into Neo4j (best-effort)."""
    from app.db.session import session_scope

    with session_scope() as session:
        DigitalTwinService(TwinRepository(session)).sync_to_graph_store(company_id)


# Debounce map so the dashboard (which polls every ~10s) can safely trigger
# seeding without re-running the pipeline over the window every few seconds.
_last_seed: dict[int, float] = {}
_seeding_now: set[int] = set()
_seed_lock = threading.Lock()


def _seed_risks_from_recent_news(company_id: int, force: bool = False) -> None:
    """Background task: run the risk pipeline over recent ALREADY-STORED news.

    The poller only processes items as they're first scraped, so news stored
    before a profile/country change never gets re-evaluated. Re-run the
    (heuristic-gated, de-duped) pipeline over the recent news window so relevant,
    matching stories surface as risks right away. ``force`` bypasses the debounce
    (used after onboarding/rebuild); otherwise it runs at most once per 90s per
    company (used by the auto-trigger on an empty dashboard).
    """
    import time

    now = time.monotonic()
    with _seed_lock:
        if company_id in _seeding_now:
            return  # a check is already running for this company (e.g. repeated clicks)
        if not force and now - _last_seed.get(company_id, 0.0) < 90.0:
            return
        _last_seed[company_id] = now
        _seeding_now.add(company_id)
    try:
        _seed_company(company_id)
    finally:
        with _seed_lock:
            _seeding_now.discard(company_id)


def _seed_company(company_id: int) -> None:
    """Run the (heuristic-gated, de-duped) pipeline over the recent news window."""
    from app.db.session import session_scope
    from app.repositories import CompanyRepository, NewsRepository
    from app.services import news_poller

    with session_scope() as session:
        company = CompanyRepository(session).get(company_id)
        if company is None:
            return
        countries = company.countries or ""
        # Scan a wide window so supply-chain disruption stories aren't pushed out
        # by the higher volume of general world/business news at the top.
        item_ids = [n.id for n in NewsRepository(session).latest(200)]
    if item_ids:
        try:
            news_poller._process_company(company_id, countries, item_ids)
        except Exception:  # noqa: BLE001 — best-effort seeding, never fail the request
            pass
