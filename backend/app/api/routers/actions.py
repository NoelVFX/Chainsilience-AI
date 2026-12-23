"""Action Center endpoints: Kanban board, status transitions, and the
mitigation feedback loop (completing a mitigation reduces the linked risk)."""
from __future__ import annotations


from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import Session

from app.api.deps import get_current_company_id
from app.core.constants import severity_color, severity_label
from app.core.logging import get_logger
from app.db.session import get_session
from app.models.entities import Action, ActionStatus, Severity
from app.repositories import ActionRepository, RiskRepository
from app.schemas.domain import (
    ActionBoardResponse,
    ActionCard,
    ActionColumn,
    MoveActionRequest,
)
from app.services.risk_scoring import RiskScoringService

logger = get_logger(__name__)

router = APIRouter(prefix="/actions", tags=["actions"])

# Ordered columns for the 5-stage workflow.
_COLUMNS: list[tuple[ActionStatus, str]] = [
    (ActionStatus.RECOMMENDED, "Recommended"),
    (ActionStatus.APPROVED, "Approved"),
    (ActionStatus.ASSIGNED, "Assigned"),
    (ActionStatus.IN_PROGRESS, "In Progress"),
    (ActionStatus.COMPLETED, "Completed"),
]


def _card(a: Action, priority: Severity | None = None) -> ActionCard:
    # An action's displayed risk level tracks its linked disruption's CURRENT
    # severity (passed in as ``priority``), so when a risk is re-scored/re-banded
    # the board reflects the new level instead of the level frozen at approval.
    prio = priority if priority is not None else a.priority
    return ActionCard(
        id=a.id, title=a.title, owner=a.owner, deadline=a.deadline,
        priority=severity_label(prio).upper(),
        priority_color=severity_color(prio), status=a.status,
    )


@router.get("", response_model=ActionBoardResponse)
def board(
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> ActionBoardResponse:
    actions = ActionRepository(session).for_company(company_id)
    # Map each linked risk to its current severity so cards show the live level.
    risk_severity = {
        r.id: r.severity for r in RiskRepository(session).for_company(company_id)
    }
    by_status: dict[ActionStatus, list[ActionCard]] = {s: [] for s, _ in _COLUMNS}
    for a in actions:
        eff = risk_severity.get(a.risk_id) if a.risk_id else None
        by_status.setdefault(a.status, []).append(_card(a, eff))
    return ActionBoardResponse(
        columns=[
            ActionColumn(key=s, name=name, items=by_status.get(s, []))
            for s, name in _COLUMNS
        ]
    )


# Facts that come from the company's own data. Completing an action changes
# them only if the company's data changed (e.g. an updated CSV with more stock
# or a newly qualified alternate), never by an assumed percentage.
_DATA_FACTORS = ("Supplier Dependency", "Inventory Coverage", "Alternative Suppliers")
_DATA_TILES = ("Inventory Coverage", "Revenue at Risk", "Affected Products",
               "Affected Customers", "Production Delay", "Recovery Time")


def _rescore_from_current_data(session: Session, risk) -> tuple[int, int] | None:
    """Re-score ``risk`` from the company's current twin and the original
    event. Returns (old_score, new_score), or None when the event or supplier
    can't be found or none of the company's data behind the risk changed."""
    from app.models.entities import Event
    from app.repositories import TwinRepository
    from app.services.digital_twin import DigitalTwinService
    from app.services.impact import ImpactService
    from app.services.matching import Match

    event = session.get(Event, risk.event_id) if risk.event_id else None
    graph = DigitalTwinService(TwinRepository(session)).build_graph(risk.company_id)
    supplier = next(
        (n for n in graph.nodes.values()
         if n.type.value == "supplier" and n.name.lower() == (risk.supplier or "").lower()),
        None,
    )
    if event is None or supplier is None:
        return None

    match = Match(supplier, 1.0, graph.cascade(supplier.key))
    impact_svc = ImpactService()
    result = RiskScoringService().score(
        event, supplier, coverage_days=impact_svc._coverage_days(match, graph)
    )
    tiles, revenue = impact_svc.predict(
        match, graph, result.score, duration_days=event.duration_days
    )

    def data_view(factors, impact):
        f = {x.get("label"): x.get("value") for x in factors or []}
        t = {x.get("label"): x.get("value") for x in impact or []}
        return ([f.get(k) for k in _DATA_FACTORS], [t.get(k) for k in _DATA_TILES])

    if data_view(result.factors, tiles) == data_view(risk.factors, risk.impact):
        return None

    old_score = risk.score
    risk.score, risk.severity, risk.confidence = result.score, result.severity, result.confidence
    risk.factors, risk.impact, risk.revenue_at_risk = result.factors, tiles, revenue
    risk.scenarios = []  # options are rebuilt from the new figures
    for column in ("factors", "impact", "scenarios"):
        flag_modified(risk, column)
    return old_score, risk.score


def _apply_mitigation_effect(
    session: Session,
    action: Action,
    *,
    apply_core_metrics: bool = True,
) -> None:
    """Record a completed mitigation on its risk and re-check the risk against
    the company's current data.

    No reduction is assumed: the risk's figures change only if the data behind
    them changed (for example an updated supply chain CSV with more inventory
    coverage or a qualified alternate supplier). The note in the reasoning says
    which happened. ``apply_core_metrics=False`` only records the action.
    """
    if not action.risk_id:
        return
    risk = RiskRepository(session).get(action.risk_id)
    if not risk:
        return

    applied_action_ids = list(risk.mitigation_action_ids or [])
    if action.id is not None and action.id not in applied_action_ids:
        applied_action_ids.append(action.id)
    risk.mitigation_action_ids = applied_action_ids

    if apply_core_metrics:
        change = _rescore_from_current_data(session, risk)
        if change:
            note = (
                f" [Mitigation completed: “{action.title}”. Re-checked against your "
                f"current supply-chain data: score {change[0]}→{change[1]}.]"
            )
        else:
            note = (
                f" [Mitigation completed: “{action.title}”. Your supply-chain data "
                "behind this risk hasn't changed, so its figures are unchanged; "
                "upload an updated CSV (e.g. new coverage_days or alt_suppliers) "
                "to reflect the mitigation.]"
            )
        risk.reasoning = (risk.reasoning or "") + note
    session.add(risk)
    session.commit()
    logger.info("Mitigation %s completed for risk %s (score %s).", action.id, risk.id, risk.score)


@router.patch("/{action_id}", response_model=ActionCard)
def move(
    action_id: int,
    payload: MoveActionRequest,
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> ActionCard:
    repo = ActionRepository(session)
    action = repo.get(action_id)
    if not action or action.company_id != company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Action not found")

    was_completed = action.status == ActionStatus.COMPLETED
    updated = repo.update_status(action, payload.status)

    # Feedback loop: apply the risk reduction exactly once, on the transition
    # into Completed.
    if payload.status == ActionStatus.COMPLETED and not was_completed:
        _apply_mitigation_effect(session, updated)

    # Reflect the linked risk's CURRENT severity (it may have just been re-banded
    # by the mitigation effect above) rather than the level frozen at approval.
    eff = None
    if updated.risk_id:
        risk = RiskRepository(session).get(updated.risk_id)
        eff = risk.severity if risk else None
    return _card(updated, eff)


@router.delete("/{action_id}")
def delete_action(
    action_id: int,
    company_id: int = Depends(get_current_company_id),
    session: Session = Depends(get_session),
) -> dict:
    """Remove a **completed** mitigation from the board (its risk reduction has
    already been applied). In-flight actions can't be deleted."""
    repo = ActionRepository(session)
    action = repo.get(action_id)
    if not action or action.company_id != company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Action not found")
    if action.status != ActionStatus.COMPLETED:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Only completed actions can be removed from the board.",
        )
    repo.delete(action)
    return {"deleted": action_id}
