"""Unknown revenue isn't shown as $0, and "Ingest live news" replies quickly."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from fastapi import BackgroundTasks

from app.api.routers import news
from app.models.entities import NewsItem, Risk
from app.services.dashboard import DashboardService
from app.services.impact import NOT_ON_FILE, revenue_label, revenue_on_file


def _risk(revenue: float, known: bool) -> Risk:
    tile = {"label": "Revenue at Risk", "value": f"${revenue:,.0f}" if known else NOT_ON_FILE}
    return Risk(company_id=1, title="r", revenue_at_risk=revenue, impact=[tile])


def test_unknown_revenue_is_labelled_not_on_file():
    unknown = _risk(0, known=False)
    assert not revenue_on_file(unknown)
    assert revenue_label(unknown) == "Revenue not on file"
    assert revenue_label(_risk(0, known=True)) == "$0 at risk"


def test_risks_without_tiles_trust_the_stored_number():
    assert revenue_on_file(Risk(company_id=1, title="old", revenue_at_risk=5000))


def test_kpi_all_unknown_says_not_on_file():
    kpi = DashboardService._revenue_kpi([_risk(0, known=False)], products=2)
    assert kpi["value"] == NOT_ON_FILE


def test_kpi_mixed_sums_known_and_counts_missing():
    kpi = DashboardService._revenue_kpi(
        [_risk(1_000_000, known=True), _risk(0, known=False), _risk(0, known=False)], products=1
    )
    assert kpi["value"] != NOT_ON_FILE and "1" in kpi["value"]
    assert kpi["sub"] == "2 disruptions without revenue on file"


def test_kpi_no_risks_is_zero():
    assert DashboardService._revenue_kpi([], products=0)["value"] != NOT_ON_FILE


def test_ingest_scrapes_then_defers_ai_work():
    scraped = [NewsItem(source="t", title="Port strike", url="https://x/1")]

    async def fake_collect(self, limit=40):
        return scraped

    bt = BackgroundTasks()
    with patch.object(news.NewsEngine, "collect_async", fake_collect), \
         patch("app.services.news_poller._persist_new", return_value=[7]) as persist, \
         patch("app.services.pipeline.IntelligencePipeline.process") as process:
        result = asyncio.run(news.ingest(bt, company_id=3))

    persist.assert_called_once_with(scraped)
    process.assert_not_called()  # no AI calls inside the request
    assert result.ingested == 1
    assert len(bt.tasks) == 1 and bt.tasks[0].args == (3, True)
