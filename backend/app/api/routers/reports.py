"""Reports endpoint (AI module 6) — executive risk briefing."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlmodel import Session

from app.api.deps import get_current_company_id
from app.db.session import get_session
from app.repositories import CompanyRepository, RiskRepository
from app.services.ai.adapter import ai_client
from app.services.impact import revenue_on_file

router = APIRouter(prefix="/reports", tags=["reports"])


class ExecutiveReport(BaseModel):
    company: str
    generated_summary: str
    top_risks: list[str]


@router.get("/executive", response_model=ExecutiveReport)
def executive_report(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> ExecutiveReport:
    company = CompanyRepository(session).get(company_id)
    risks = RiskRepository(session).for_company(company_id)[:5]
    top = [f"{r.title} — {r.severity.value} (score {r.score})" for r in risks]

    known = [r for r in risks if revenue_on_file(r) and r.revenue_at_risk]
    if not known:
        exposure = "combined revenue exposure is not on file"
    else:
        total = sum(r.revenue_at_risk for r in known)
        exposure = f"estimated combined revenue exposure is ${total:,.0f}"
        if len(known) < len(risks):
            exposure += f" (for {len(known)} of them; the rest have no revenue on file)"
    fallback = (
        f"{company.name if company else 'The company'} currently faces "
        f"{len(risks)} notable supply-chain risks; {exposure}. The highest-priority "
        f"item is '{risks[0].title}'. Recommended focus: customer notification and "
        f"the top-ranked mitigation scenario."
        if risks
        else "No significant supply-chain risks detected."
    )
    summary = ai_client.executive_report(
        {"company": company.name if company else "", "top_risks": top,
         "revenue_exposure": exposure if risks else "",
         "fallback_report": fallback}
    )
    return ExecutiveReport(
        company=company.name if company else "",
        generated_summary=summary or fallback,
        top_risks=top,
    )
