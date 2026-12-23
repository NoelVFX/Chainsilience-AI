"""Supply-chain CSV upload and "Update company data" keep the twin consistent.

* A bad file is rejected before anything changes.
* A new upload replaces the whole twin (a corrected CSV takes effect).
* Editing the profile without a file keeps an uploaded supply chain.
"""
from __future__ import annotations

import asyncio
import io

import pytest
from fastapi import BackgroundTasks, HTTPException, UploadFile
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routers.company import rebuild_company, upload_twin_csv
from app.models.entities import Company, Node, Risk
from app.schemas.domain import OnboardingRequest
from app.services.twin_builder import TwinBuilder, is_placeholder

CSV_A = (
    "key,type,name,country,supplies,requires\n"
    "sup_a,supplier,Alpha Wafers,Japan,cmp_wafer,\n"
    "cmp_wafer,component,Wafer,,,\n"
    "prd_x,product,Processor X,,,cmp_wafer\n"
)
CSV_B = (
    "key,type,name,country,supplies,requires\n"
    "sup_b,supplier,Beta Chips,Chile,cmp_chip,\n"
    "cmp_chip,component,Chip,,,\n"
)


@pytest.fixture()
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def company(session):
    c = Company(name="Test Co", industry="Semiconductors", countries="Japan", primary_products="Processor X")
    session.add(c)
    session.commit()
    session.refresh(c)
    return c


def _upload(session, company_id, text):
    file = UploadFile(file=io.BytesIO(text.encode()), filename="chain.csv")
    return asyncio.run(upload_twin_csv(BackgroundTasks(), file, company_id, session))


def _keys(session, company_id):
    return {n.key for n in session.exec(select(Node).where(Node.company_id == company_id)).all()}


def _profile(company, **changes):
    data = dict(
        company_name=company.name, industry=company.industry, countries=company.countries,
        risk_tolerance="Balanced", primary_products=company.primary_products,
    )
    data.update(changes)
    return OnboardingRequest(**data)


def test_upload_builds_twin(session, company):
    res = _upload(session, company.id, CSV_A)
    assert res["created"] == 3
    assert _keys(session, company.id) == {"sup_a", "cmp_wafer", "prd_x"}


def test_reupload_replaces_whole_twin_and_clears_risks(session, company):
    _upload(session, company.id, CSV_A)
    session.add(Risk(company_id=company.id, title="Old risk", supplier="Alpha Wafers"))
    session.commit()

    res = _upload(session, company.id, CSV_B)

    assert res["replaced_nodes"] == 3
    assert _keys(session, company.id) == {"sup_b", "cmp_chip"}
    assert session.exec(select(Risk).where(Risk.company_id == company.id)).all() == []


@pytest.mark.parametrize(
    "bad, message",
    [
        ("", "empty"),
        ("key,kind,label\nsup_a,supplier,Alpha\n", "missing the column"),
        ("key,type,name\nx,spaceship,Thing\n", "No usable rows"),
        ("key,type,name\ncmp_wafer,component,Wafer\n", "no supplier rows"),
    ],
)
def test_bad_file_is_rejected_and_twin_untouched(session, company, bad, message):
    _upload(session, company.id, CSV_A)
    with pytest.raises(HTTPException) as err:
        _upload(session, company.id, bad)
    assert err.value.status_code == 400
    assert message in err.value.detail
    assert _keys(session, company.id) == {"sup_a", "cmp_wafer", "prd_x"}


def test_profile_edit_keeps_uploaded_supply_chain(session, company):
    _upload(session, company.id, CSV_A)
    rebuild_company(_profile(company, countries="Japan, Chile"), BackgroundTasks(), company.id, session)
    assert _keys(session, company.id) == {"sup_a", "cmp_wafer", "prd_x"}
    assert session.get(Company, company.id).countries == "Japan, Chile"


def test_profile_edit_rebuilds_placeholder_twin(session, company):
    TwinBuilder(session).bootstrap_from_profile(company)
    rebuild_company(_profile(company, countries="Chile"), BackgroundTasks(), company.id, session)
    nodes = session.exec(select(Node).where(Node.company_id == company.id)).all()
    assert nodes and all(is_placeholder(n) for n in nodes)
    assert any(n.country == "Chile" for n in nodes)


def test_profile_save_before_upload_leaves_twin_alone(session, company):
    _upload(session, company.id, CSV_A)
    rebuild_company(_profile(company, has_csv=True), BackgroundTasks(), company.id, session)
    assert _keys(session, company.id) == {"sup_a", "cmp_wafer", "prd_x"}


def test_template_upload_stores_the_mitigation_figures(session, company):
    from pathlib import Path

    template = Path(__file__).resolve().parents[2] / "frontend/public/templates/supply-chain-template.csv"
    res = _upload(session, company.id, template.read_text(encoding="utf-8"))
    assert res["created"] == 10 and res["problems"] == []
    nodes = {n.key: n.attributes for n in session.exec(select(Node).where(Node.company_id == company.id))}
    assert nodes["sup_wafer_co"]["switch_cost"] == 90000
    assert nodes["sup_wafer_co"]["switch_lead_days"] == 21
    mcu = nodes["cmp_mcu"]
    assert (mcu["unit_cost"], mcu["daily_usage"], mcu["restock_lead_days"]) == (4.5, 2000, 10)
    assert (mcu["air_freight_cost_per_day"], mcu["air_freight_lead_days"]) == (3000, 3)


def test_upload_sets_countries_and_products_from_the_file(session, company):
    # Declared "Japan" only; the file adds Chile. News is matched against the
    # declared countries, so they must follow the file.
    _upload(session, company.id, CSV_B + "prd_y,product,Board Y,USA,,cmp_chip\n")
    session.refresh(company)
    assert company.countries == "Chile, USA"
    assert company.primary_products == "Board Y"
    assert company.name == "Test Co" and company.industry == "Semiconductors"
