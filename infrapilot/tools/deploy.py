"""Deploy a registered application's already-tagged release through GitHub Actions."""

import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from infrapilot.config import settings
from infrapilot.database import SessionLocal
from infrapilot.models import DeploymentRecord
from infrapilot.services.github_actions import (
    GitHubActionsClient,
    ReleaseTagNotFound,
)
from infrapilot.services.healthcheck import check_health
from infrapilot.tools.common import find_application


class DeployReleaseInput(BaseModel):
    """Arguments for an explicit release deployment request."""

    model_config = ConfigDict(extra="forbid")

    application_name: str = Field(
        min_length=1,
        max_length=100,
        description="Registered application name or alias.",
    )
    version: str = Field(
        min_length=1,
        max_length=128,
        description="Existing Git tag for the release, such as v1.1.0.",
    )


async def _update_deployment(record_id: UUID, **values: str | int | None) -> None:
    async with SessionLocal() as session:
        record = await session.get(DeploymentRecord, record_id)
        if record is None:
            return
        for name, value in values.items():
            setattr(record, name, value)
        await session.commit()


async def deploy_release(application_name: str, version: str) -> dict[str, str | int | None]:
    """Verify the release tag, run its workflow, and check the deployed health endpoint.

    This tool is intended for an explicit user request to deploy a specific tag.
    The model never supplies repository, workflow, or AWS resource identifiers.
    """
    version = version.strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
        raise ValueError("Version must be a valid release tag")
    application = await find_application(application_name)
    if not settings.github_token:
        raise RuntimeError("GITHUB_TOKEN is not configured")

    async with SessionLocal() as session:
        active_record = await session.scalar(
            select(DeploymentRecord)
            .where(
                DeploymentRecord.application_id == application.id,
                DeploymentRecord.version == version,
                DeploymentRecord.status.in_(["validating_tag", "dispatching"]),
                DeploymentRecord.created_at
                >= datetime.now(timezone.utc)
                - timedelta(
                    seconds=(
                        settings.github_workflow_timeout_seconds
                        + settings.github_run_lookup_timeout_seconds
                        + settings.healthcheck_timeout_seconds
                        + 120
                    )
                ),
            )
            .order_by(DeploymentRecord.created_at.desc())
            .limit(1)
        )
        if active_record is not None:
            return {
                "application": application.name,
                "version": version,
                "status": "already_in_progress",
                "workflow_run_id": active_record.workflow_run_id,
                "workflow_url": active_record.workflow_url,
                "details": "A recent deployment of this version is already in progress; no workflow was triggered.",
            }

        record = DeploymentRecord(
            application_id=application.id,
            version=version,
            status="validating_tag",
        )
        session.add(record)
        await session.commit()
        await session.refresh(record)
        record_id = record.id

    github = GitHubActionsClient(settings.github_token)
    try:
        await github.ensure_tag_exists(
            application.github_owner,
            application.github_repo,
            version,
        )
        await _update_deployment(record_id, status="dispatching")
        workflow = await github.dispatch_and_wait(
            owner=application.github_owner,
            repository=application.github_repo,
            workflow_id=application.workflow_id,
            ref=application.dispatch_ref,
            version=version,
        )
    except ReleaseTagNotFound:
        detail = f"Tag {version} was not found; no deployment workflow was triggered."
        await _update_deployment(record_id, status="tag_not_found", details=detail)
        return {
            "application": application.name,
            "version": version,
            "status": "tag_not_found",
            "details": detail,
        }
    except Exception as exc:
        detail = f"Deployment workflow failed ({exc.__class__.__name__})."
        await _update_deployment(record_id, status="failed", details=detail)
        return {"application": application.name, "version": version, "status": "failed", "details": detail}
    finally:
        await github.aclose()

    await _update_deployment(
        record_id,
        workflow_run_id=workflow.run_id,
        workflow_url=workflow.run_url,
    )
    if workflow.conclusion != "success":
        detail = f"GitHub Actions completed with conclusion: {workflow.conclusion}"
        await _update_deployment(record_id, status="failed", details=detail)
        return {
            "application": application.name,
            "version": version,
            "status": "failed",
            "workflow_run_id": workflow.run_id,
            "workflow_url": workflow.run_url,
            "details": detail,
        }
    if workflow.deploy_job_skipped:
        detail = "Image workflow succeeded, but the ECS deployment job was skipped."
        await _update_deployment(record_id, status="deployment_skipped", details=detail)
        return {
            "application": application.name,
            "version": version,
            "status": "deployment_skipped",
            "workflow_run_id": workflow.run_id,
            "workflow_url": workflow.run_url,
            "details": detail,
        }

    healthy, detail = await check_health(application)
    status = "succeeded" if healthy else "health_failed"
    await _update_deployment(
        record_id,
        status=status,
        health_status="healthy" if healthy else "unhealthy",
        details=detail,
    )
    return {
        "application": application.name,
        "version": version,
        "status": status,
        "workflow_run_id": workflow.run_id,
        "workflow_url": workflow.run_url,
        "health_status": "healthy" if healthy else "unhealthy",
        "details": detail,
    }
