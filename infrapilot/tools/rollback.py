"""Pause the graph for approval before redeploying the previous successful release."""

import re
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from langgraph.types import interrupt

from infrapilot.config import settings
from infrapilot.database import SessionLocal
from infrapilot.models import Application, DeploymentRecord, RollbackApproval
from infrapilot.services.approval_runtime import approval_for_thread, forget_approval_thread
from infrapilot.services.github_actions import GitHubActionsClient
from infrapilot.tools.common import find_application
from infrapilot.tools.deploy import deploy_release


class ProposeRollbackInput(BaseModel):
    """The model names the registered app; InfraPilot resolves its prior release."""

    model_config = ConfigDict(extra="forbid")

    application_name: str = Field(min_length=1, max_length=100)
    reason: str = Field(
        min_length=5,
        max_length=1000,
        description="Brief evidence-based reason for proposing the rollback.",
    )


async def propose_rollback(
    application_name: str,
    reason: str,
    thread_id: str,
) -> dict[str, Any]:
    """Pause for approval, then deploy the selected previous release on resume."""
    args = ProposeRollbackInput(
        application_name=application_name.strip(),
        reason=reason.strip(),
    )
    existing_approval_id = approval_for_thread(thread_id)
    if existing_approval_id:
        async with SessionLocal() as session:
            approval = await session.get(RollbackApproval, existing_approval_id)
            if approval is None:
                raise ValueError("The pending rollback request no longer exists")
            application = await session.get(Application, approval.application_id)
            if application is None:
                raise ValueError("The rollback application's registry record no longer exists")
            target_version = approval.target_version
        async with SessionLocal() as session:
            versions = await session.scalars(
                select(DeploymentRecord.version)
                .where(
                    DeploymentRecord.application_id == application.id,
                    DeploymentRecord.status == "succeeded",
                )
                .order_by(DeploymentRecord.created_at.desc())
            )
            distinct_versions = list(dict.fromkeys(versions.all()))
            current_version = next(
                (version for version in distinct_versions if version != target_version),
                target_version,
            )
    else:
        application = await find_application(args.application_name)
        async with SessionLocal() as session:
            recorded_versions = await session.scalars(
                select(DeploymentRecord.version)
                .where(
                    DeploymentRecord.application_id == application.id,
                    DeploymentRecord.status == "succeeded",
                )
                .order_by(DeploymentRecord.created_at.desc())
            )
            # Multiple successful deploys of one tag are one release in this history.
            distinct_versions = list(dict.fromkeys(recorded_versions.all()))
        if len(distinct_versions) < 2:
            raise ValueError(
                "At least two distinct successful releases are required to identify a previous version"
            )
        current_version, target_version = distinct_versions[:2]
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", target_version):
            raise ValueError("Previous deployment has an invalid release tag")

        if not settings.github_token:
            raise RuntimeError("GITHUB_TOKEN is not configured")
        github = GitHubActionsClient(settings.github_token)
        try:
            await github.ensure_tag_exists(
                application.github_owner,
                application.github_repo,
                target_version,
            )
        finally:
            await github.aclose()

    if existing_approval_id:
        approval_id = UUID(existing_approval_id)
    else:
        async with SessionLocal() as session:
            approval = RollbackApproval(
                application_id=application.id,
                target_version=target_version,
                reason=args.reason,
            )
            session.add(approval)
            await session.commit()
            await session.refresh(approval)
            approval_id = approval.id

    approval_url = f"{settings.public_base_url.rstrip('/')}/rollback-approvals/{approval_id}"
    decision = interrupt(
        {
            "approval_id": str(approval_id),
            "application": application.name,
            "current_version": current_version,
            "target_version": target_version,
            "approval_url": approval_url,
            "reason": args.reason,
        }
    )

    async with SessionLocal() as session:
        approval = await session.get(RollbackApproval, approval_id)
        if approval is None:
            raise ValueError("The rollback approval record no longer exists")
        if not decision.get("approved"):
            if approval.status != "rejected":
                raise ValueError("Rollback was not rejected through the authorized approval API")
            forget_approval_thread(str(approval_id))
            return {"approval_id": str(approval_id), "status": "rejected", "target_version": target_version}
        if approval.status != "approved":
            raise ValueError("Rollback was not approved through the authorized approval API")
        approval.status = "executing"
        await session.commit()

    try:
        result = await deploy_release(application.name, target_version)
    except Exception as exc:
        result = {
            "status": "failed",
            "details": f"Rollback execution failed ({exc.__class__.__name__}).",
        }

    async with SessionLocal() as session:
        approval = await session.get(RollbackApproval, approval_id)
        if approval is not None:
            approval.status = "completed" if result.get("status") == "succeeded" else "failed"
            approval.execution_details = str(result)
            await session.commit()
    forget_approval_thread(str(approval_id))
    return {
        "approval_id": str(approval_id),
        "target_version": target_version,
        **result,
    }
