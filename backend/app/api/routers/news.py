"""News endpoints: recent feed + live ingestion through the AI pipeline."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel
from sqlmodel import Session

from app.api.deps import get_current_company_id
from app.core.timeutil import relative_time
from app.db.session import get_session
from app.schemas.domain import NewsCard
from app.services.news_engine import NewsEngine

router = APIRouter(prefix="/news", tags=["news"])


class IngestResult(BaseModel):
    ingested: int
    filtered: int
    matched: int
    new_risks: list[int]
    provider: str
    message: str


@router.get("", response_model=list[NewsCard])
def recent_news(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> list[NewsCard]:
    """Recent news that touches THIS company's supply chain.

    Prioritises the news behind the company's own risks and other relevant items;
    returns an empty result when no company-relevant news is available.
    """
    from app.services.news_feed import relevant_news

    return [
        NewsCard(id=n.id, source=n.source, title=n.title,
                 time=relative_time(n.published_at), url=n.url or "")
        for n in relevant_news(session, company_id, limit=20)
    ]


@router.post("/ingest", response_model=IngestResult)
async def ingest(
    background_tasks: BackgroundTasks,
    company_id: int = Depends(get_current_company_id),
) -> IngestResult:
    """Scrape the feeds now, then check recent news against the supply chain.

    Only the scrape happens in the request: all feeds are fetched at once, so
    it is bounded by one feed timeout (~8s). Running every headline through
    the AI agents takes far longer than a browser will wait, so that part runs
    as a background task over the recent news window (new headlines included);
    the dashboard refreshes every few seconds and shows new disruptions as
    they're made.
    """
    from app.api.routers.company import _seed_risks_from_recent_news
    from app.services import news_poller
    from app.services.ai.adapter import ai_client

    scraped = await NewsEngine().collect_async(limit=120)
    new_ids = await asyncio.to_thread(news_poller._persist_new, scraped)
    background_tasks.add_task(_seed_risks_from_recent_news, company_id, True)

    msg = (
        f"Scanned {len(scraped)} headline(s); {len(new_ids)} were new. Checking recent "
        "news against your supply chain now; new disruptions will appear here within a "
        "minute or two."
    )
    return IngestResult(
        ingested=len(new_ids), filtered=0, matched=0,
        new_risks=[], provider=ai_client.provider, message=msg,
    )
