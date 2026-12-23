"""Clear one company's disruptions and rebuild them from this week's news.

Deletes the company's risks, actions, email drafts, recommendation feedback
and the events behind those risks. Keeps the company, its users, its supply
chain map (Digital Twin) and the shared news archive.

Then, unless --no-backfill is given, it runs the risk pipeline over the news
from the last ``news_max_age_days`` days, so the dashboard starts with current
disruptions instead of empty. After that the news poller keeps adding new ones.

Dry run (default) only prints what would be deleted:

    python -m app.scripts.reset_risks --email you@example.com

Delete for real:

    python -m app.scripts.reset_risks --email you@example.com --yes
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, select

from app.core.config import settings
from app.db.session import engine
from app.models.entities import Action, Company, EmailDraft, Event, Feedback, NewsItem, Risk, User


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _find_company(session: Session, email: str | None, company_id: int | None) -> Company:
    if company_id is not None:
        company = session.get(Company, company_id)
        if company is None:
            sys.exit(f"No company with id {company_id}.")
        return company
    user = session.exec(select(User).where(User.email == email.strip().lower())).first()
    if user is None:
        user = session.exec(select(User).where(User.email == email.strip())).first()
    if user is None:
        sys.exit(f"No user with email {email}.")
    if user.company_id is None:
        sys.exit(f"{email} is not linked to a company yet (onboarding not finished).")
    return session.get(Company, user.company_id)


def _delete_company_risk_data(session: Session, company_id: int) -> dict[str, int]:
    risks = session.exec(select(Risk).where(Risk.company_id == company_id)).all()
    risk_ids = {r.id for r in risks}
    event_ids = {r.event_id for r in risks if r.event_id is not None}
    # Events can be shared with another company's risk; keep those.
    if event_ids:
        shared = session.exec(
            select(Risk.event_id).where(Risk.event_id.in_(event_ids), Risk.company_id != company_id)
        ).all()
        event_ids -= set(shared)

    counts: dict[str, int] = {}
    # Children first, so foreign keys never point at a deleted row.
    for label, model in (("feedback", Feedback), ("email drafts", EmailDraft), ("actions", Action)):
        rows = session.exec(select(model).where(model.company_id == company_id)).all()
        for row in rows:
            session.delete(row)
        counts[label] = len(rows)
    session.flush()
    # Actions / drafts of another company never reference this company's risks,
    # but guard anyway so the risk delete can't hit a foreign-key error.
    for model in (EmailDraft, Action):
        for row in session.exec(select(model).where(model.risk_id.in_(risk_ids))).all() if risk_ids else []:
            session.delete(row)
    session.flush()
    for r in risks:
        session.delete(r)
    counts["risks"] = len(risks)
    session.flush()
    events = session.exec(select(Event).where(Event.id.in_(event_ids))).all() if event_ids else []
    for e in events:
        session.delete(e)
    counts["events"] = len(events)
    return counts


def _recent_news_ids(session: Session) -> list[int]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.news_max_age_days)
    rows = session.exec(select(NewsItem.id, NewsItem.published_at)).all()
    recent = [(nid, _aware(pub)) for nid, pub in rows if pub and _aware(pub) >= cutoff]
    recent.sort(key=lambda r: r[1], reverse=True)  # newest first
    return [nid for nid, _ in recent]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--email", help="email of a user in the company to reset")
    who.add_argument("--company-id", type=int, help="id of the company to reset")
    parser.add_argument("--yes", action="store_true", help="actually delete (default is a dry run)")
    parser.add_argument("--no-backfill", action="store_true", help="don't rebuild risks from this week's news")
    args = parser.parse_args(argv)

    with Session(engine) as session:
        company = _find_company(session, args.email, args.company_id)
        company_id, countries = company.id, company.countries or ""
        risks = session.exec(select(Risk).where(Risk.company_id == company_id)).all()
        recent = _recent_news_ids(session)
        print(f"Company: {company.name} (id {company_id})")
        print(f"Risks now: {len(risks)}", end="")
        if risks:
            oldest = min(_aware(r.created_at) for r in risks)
            newest = max(_aware(r.created_at) for r in risks)
            print(f", created {oldest:%Y-%m-%d} to {newest:%Y-%m-%d}")
        else:
            print()
        print(f"News from the last {settings.news_max_age_days} days available for backfill: {len(recent)}")

        if not args.yes:
            print("\nDry run: nothing deleted. Add --yes to delete these and rebuild.")
            return

        counts = _delete_company_risk_data(session, company_id)
        session.commit()
        print("Deleted: " + ", ".join(f"{n} {label}" for label, n in counts.items()))

    if args.no_backfill:
        print("Skipped backfill. New disruptions will appear as the news poller finds them.")
        return

    from app.services.news_poller import _process_company

    print("Rebuilding risks from recent news (this calls the LLM; can take a few minutes)...")
    made = _process_company(company_id, countries, recent)
    print(f"Created {made} new risk(s) from recent news (cap per run: {settings.news_poll_max_new_risks}).")
    if not made:
        # _process_company only reindexes RAG when it made risks; drop stale ones.
        try:
            from app.services.rag_company import get_company_rag

            get_company_rag().reindex(company_id)
        except Exception as exc:  # noqa: BLE001
            print(f"RAG reindex skipped ({exc}).")
    print("Done. The news poller will keep adding disruptions as they're reported.")


if __name__ == "__main__":
    main()
