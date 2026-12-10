"""Read-only ECS service inspection, scoped to the application registry."""

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from infrapilot.services.aws_session import create_aws_session
from infrapilot.tools.common import find_application


class InspectEcsServiceInput(BaseModel):
    """Arguments accepted from an agent tool call."""

    model_config = ConfigDict(extra="forbid")

    application_name: str = Field(
        min_length=1,
        max_length=100,
        description="Registered application name or alias, for example payment-api.",
    )


async def inspect_ecs_service(application_name: str) -> dict[str, Any]:
    """Return ECS counts, deployment rollout state, and recent service events.

    The model supplies only a registered application name. Cluster, service, and region
    are always read from the trusted app_registry row.
    """
    arguments = InspectEcsServiceInput(application_name=application_name.strip())
    app = await find_application(arguments.application_name)

    def read_service() -> dict[str, Any]:
        aws_session = create_aws_session()
        ecs = aws_session.client("ecs", region_name=app.aws_region)
        response = ecs.describe_services(
            cluster=app.ecs_cluster,
            services=[app.ecs_service],
        )
        services = response.get("services", [])
        if not services:
            return {"status": "missing", "failures": response.get("failures", [])}

        service = services[0]
        return {
            "application": app.name,
            "cluster": app.ecs_cluster,
            "service": app.ecs_service,
            "region": app.aws_region,
            "status": service.get("status"),
            "desired_count": service.get("desiredCount"),
            "running_count": service.get("runningCount"),
            "pending_count": service.get("pendingCount"),
            "deployments": [
                {
                    "status": deployment.get("status"),
                    "rollout_state": deployment.get("rolloutState"),
                    "desired_count": deployment.get("desiredCount"),
                    "running_count": deployment.get("runningCount"),
                    "failed_tasks": deployment.get("failedTasks"),
                }
                for deployment in service.get("deployments", [])
            ],
            "recent_events": [
                event.get("message", "") for event in service.get("events", [])[:10]
            ],
        }

    return await asyncio.to_thread(read_service)
