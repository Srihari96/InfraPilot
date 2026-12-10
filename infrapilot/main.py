"""FastAPI routes for the application registry and first agent command flow."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession

from infrapilot.agent import (
    answer_command,
    create_agent_graph,
    explicit_deploy_request,
    explicit_rollback_request,
)
from infrapilot.config import settings
from infrapilot.database import SessionLocal, engine, get_session
from infrapilot.models import Application, Base, DeploymentRecord, RollbackApproval
from infrapilot.schemas import (
    AgentCommandResponse,
    ApplicationCreate,
    ApplicationView,
    CommandRequest,
    RollbackApprovalView,
    RollbackDecision,
)
from infrapilot.security import require_agent_key, require_approver_key
from infrapilot.services.observability import (
    flush_langfuse,
    initialize_langfuse,
    langfuse_trace_config,
)
from infrapilot.services.approval_runtime import (
    clear_approval_threads,
    forget_approval_thread,
    thread_for_approval,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_langfuse()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    # The in-memory saver cannot restore a paused run after process restart.
    clear_approval_threads()
    async with SessionLocal() as session:
        await session.execute(
            update(RollbackApproval)
            .where(RollbackApproval.status == "pending")
            .values(status="expired", execution_details="API restarted; in-memory graph state was lost")
        )
        await session.execute(
            update(RollbackApproval)
            .where(RollbackApproval.status.in_(["approved", "executing"]))
            .values(status="interrupted", execution_details="API restarted; inspect ECS before retrying")
        )
        await session.commit()
    if settings.openai_api_key:
        app.state.read_graph = create_agent_graph(allow_deployment=False)
        app.state.rollback_checkpointer = InMemorySaver()
        app.state.rollback_graph = create_agent_graph(
            allow_deployment=False,
            allow_rollback=True,
            checkpointer=app.state.rollback_checkpointer,
        )
        app.state.deploy_graph = create_agent_graph(allow_deployment=True)
    else:
        app.state.read_graph = None
        app.state.rollback_checkpointer = None
        app.state.rollback_graph = None
        app.state.deploy_graph = None
    yield
    flush_langfuse()
    await engine.dispose()


app = FastAPI(title="InfraPilot", version="0.1.0", lifespan=lifespan)
DEMO_PAGE = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
async def demo_page() -> FileResponse:
    """Serve the lightweight browser demo for the agent command endpoint."""
    return FileResponse(DEMO_PAGE, media_type="text/html")


async def _approval_view(session: AsyncSession, approval: RollbackApproval) -> dict:
    application = await session.get(Application, approval.application_id)
    if application is None:
        raise HTTPException(status_code=404, detail="Approval application no longer exists")
    current_version = await session.scalar(
        select(DeploymentRecord.version)
        .where(
            DeploymentRecord.application_id == application.id,
            DeploymentRecord.status == "succeeded",
        )
        .order_by(DeploymentRecord.created_at.desc())
        .limit(1)
    )
    return RollbackApprovalView(
        id=approval.id,
        application_name=application.name,
        current_version=current_version,
        target_version=approval.target_version,
        status=approval.status,
        reason=approval.reason,
        requested_by=approval.requested_by,
        decided_by=approval.decided_by,
        decision_note=approval.decision_note,
        execution_details=approval.execution_details,
        created_at=approval.created_at,
        decided_at=approval.decided_at,
    ).model_dump(mode="json")


@app.get(
    "/rollback-approvals",
    response_model=list[RollbackApprovalView],
    dependencies=[Depends(require_approver_key)],
)
async def list_rollback_approvals(
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(
        minutes=settings.rollback_approval_ttl_minutes
    )
    expired = await session.execute(
        update(RollbackApproval)
        .where(
            RollbackApproval.status == "pending",
            RollbackApproval.created_at < cutoff,
        )
        .values(status="expired")
    )
    if expired.rowcount:
        await session.commit()
    approvals = await session.scalars(
        select(RollbackApproval)
        .where(RollbackApproval.status == "pending")
        .order_by(RollbackApproval.created_at)
    )
    return [await _approval_view(session, approval) for approval in approvals]


@app.get(
    "/rollback-approvals/{approval_id}",
    response_model=RollbackApprovalView,
    dependencies=[Depends(require_approver_key)],
)
async def get_rollback_approval(
    approval_id: UUID,
    session: AsyncSession = Depends(get_session),
) -> dict:
    approval = await session.get(RollbackApproval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Rollback approval not found")
    return await _approval_view(session, approval)


@app.post(
    "/rollback-approvals/{approval_id}/approve",
    response_model=RollbackApprovalView,
    dependencies=[Depends(require_approver_key)],
)
async def approve_rollback(
    approval_id: UUID,
    request: RollbackDecision,
    session: AsyncSession = Depends(get_session),
) -> dict:
    thread_id = thread_for_approval(str(approval_id))
    if thread_id is None:
        raise HTTPException(
            status_code=410,
            detail="This approval has no live in-memory graph thread; request a new rollback proposal",
        )
    cutoff = datetime.now(timezone.utc) - timedelta(
        minutes=settings.rollback_approval_ttl_minutes
    )
    approval = await session.scalar(
        update(RollbackApproval)
        .where(
            RollbackApproval.id == approval_id,
            RollbackApproval.status == "pending",
            RollbackApproval.created_at >= cutoff,
        )
        .values(
            status="approved",
            decided_by=settings.approver_name,
            decision_note=request.decision_note,
            decided_at=datetime.now(timezone.utc),
        )
        .returning(RollbackApproval)
    )
    if approval is None:
        await session.rollback()
        exists = await session.get(RollbackApproval, approval_id)
        if exists is None:
            raise HTTPException(status_code=404, detail="Rollback approval not found")
        if exists.status == "pending" and exists.created_at < cutoff:
            exists.status = "expired"
            await session.commit()
            raise HTTPException(status_code=410, detail="Rollback approval has expired")
        raise HTTPException(status_code=409, detail=f"Approval is already {exists.status}")
    await session.commit()

    try:
        if app.state.rollback_graph is None:
            raise RuntimeError("Rollback graph is unavailable")
        resume_config = {
            "recursion_limit": settings.max_tool_rounds * 2 + 2,
            "configurable": {"thread_id": thread_id},
        }
        resume_config.update(
            langfuse_trace_config(
                session_id=thread_id,
                name="infrapilot-rollback-approval-resume",
                tags=["rollback", "approval-approved"],
            )
        )
        await app.state.rollback_graph.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "decision_note": request.decision_note,
                }
            ),
            config=resume_config,
        )
    except Exception as exc:
        await session.refresh(approval)
        if approval.status not in {"completed", "failed"}:
            approval.status = "interrupted"
            approval.execution_details = f"Graph resume failed ({exc.__class__.__name__}); inspect ECS before retrying"
            await session.commit()
        forget_approval_thread(str(approval_id))
        if approval.status in {"completed", "failed"}:
            return await _approval_view(session, approval)
        raise HTTPException(status_code=502, detail="Could not resume the approved rollback") from exc
    await session.refresh(approval)
    forget_approval_thread(str(approval_id))
    if approval.status == "approved":
        approval.status = "failed"
        approval.execution_details = "Graph resumed without completing the deployment tool"
        await session.commit()
        await session.refresh(approval)
    return await _approval_view(session, approval)


@app.post(
    "/rollback-approvals/{approval_id}/reject",
    response_model=RollbackApprovalView,
    dependencies=[Depends(require_approver_key)],
)
async def reject_rollback(
    approval_id: UUID,
    request: RollbackDecision,
    session: AsyncSession = Depends(get_session),
) -> dict:
    thread_id = thread_for_approval(str(approval_id))
    if thread_id is None:
        raise HTTPException(
            status_code=410,
            detail="This approval has no live in-memory graph thread; request a new rollback proposal",
        )
    approval = await session.scalar(
        update(RollbackApproval)
        .where(RollbackApproval.id == approval_id, RollbackApproval.status == "pending")
        .values(
            status="rejected",
            decided_by=settings.approver_name,
            decision_note=request.decision_note,
            decided_at=datetime.now(timezone.utc),
        )
        .returning(RollbackApproval)
    )
    if approval is None:
        await session.rollback()
        exists = await session.get(RollbackApproval, approval_id)
        if exists is None:
            raise HTTPException(status_code=404, detail="Rollback approval not found")
        raise HTTPException(status_code=409, detail=f"Approval is already {exists.status}")
    await session.commit()
    if app.state.rollback_graph is None:
        raise HTTPException(status_code=503, detail="Rollback graph is unavailable")
    try:
        resume_config = {
            "recursion_limit": settings.max_tool_rounds * 2 + 2,
            "configurable": {"thread_id": thread_id},
        }
        resume_config.update(
            langfuse_trace_config(
                session_id=thread_id,
                name="infrapilot-rollback-approval-resume",
                tags=["rollback", "approval-rejected"],
            )
        )
        await app.state.rollback_graph.ainvoke(
            Command(resume={"approved": False, "decision_note": request.decision_note}),
            config=resume_config,
        )
    finally:
        forget_approval_thread(str(approval_id))
    return await _approval_view(session, approval)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/applications",
    response_model=ApplicationView,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_agent_key)],
)
async def register_application(
    request: ApplicationCreate,
    session: AsyncSession = Depends(get_session),
) -> Application:
    values = request.model_dump()
    values["name"] = values["name"].strip()
    values["aliases"] = [alias.strip() for alias in values["aliases"] if alias.strip()]
    application = Application(**values)
    session.add(application)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Application name already exists") from exc
    await session.refresh(application)
    return application


@app.get(
    "/applications",
    response_model=list[ApplicationView],
    dependencies=[Depends(require_agent_key)],
)
async def list_applications(
    session: AsyncSession = Depends(get_session),
) -> list[Application]:
    result = await session.scalars(select(Application).order_by(Application.name))
    return list(result.all())


@app.post(
    "/agent/commands",
    response_model=AgentCommandResponse,
    dependencies=[Depends(require_agent_key)],
)
async def handle_command(
    request: CommandRequest,
    session: AsyncSession = Depends(get_session),
) -> AgentCommandResponse:
    applications = await session.scalars(
        select(Application).where(Application.enabled.is_(True)).order_by(Application.name)
    )
    registry = [
        {"name": application.name, "aliases": application.aliases}
        for application in applications
    ]
    deploy_requested = explicit_deploy_request(request.prompt)
    rollback_requested = explicit_rollback_request(request.prompt)
    if deploy_requested:
        graph = app.state.deploy_graph
    elif rollback_requested:
        graph = app.state.rollback_graph
    else:
        graph = app.state.read_graph
    if graph is None:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured")
    try:
        result = await answer_command(graph, request.prompt, registry)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"The model request failed ({exc.__class__.__name__}).",
        ) from exc
    return AgentCommandResponse(**result)
