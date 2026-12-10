"""Call the public health endpoint for the newest running ECS task."""

import asyncio
from typing import Any

import httpx
from botocore.config import Config

from infrapilot.config import settings
from infrapilot.services.aws_session import create_aws_session


class ECSDiscoveryError(RuntimeError):
    """The service has no running task with a discoverable public address."""


def _current_task_url(application: Any) -> str:
    aws_config = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})
    aws_session = create_aws_session()
    ecs = aws_session.client("ecs", region_name=application.aws_region, config=aws_config)
    service_response = ecs.describe_services(
        cluster=application.ecs_cluster,
        services=[application.ecs_service],
    )
    services = service_response.get("services", [])
    if not services or services[0].get("runningCount", 0) < 1:
        raise ECSDiscoveryError("ECS service has no running tasks")

    task_response = ecs.list_tasks(
        cluster=application.ecs_cluster,
        serviceName=application.ecs_service,
        desiredStatus="RUNNING",
    )
    task_arns = task_response.get("taskArns", [])
    if not task_arns:
        raise ECSDiscoveryError("ECS returned no running task")
    tasks_response = ecs.describe_tasks(cluster=application.ecs_cluster, tasks=task_arns[:10])
    tasks = sorted(
        tasks_response.get("tasks", []),
        key=lambda task: task.get("startedAt"),
        reverse=True,
    )

    interface_ids = []
    for task in tasks:
        for attachment in task.get("attachments", []):
            if attachment.get("type") != "ElasticNetworkInterface":
                continue
            details = {item.get("name"): item.get("value") for item in attachment.get("details", [])}
            if details.get("networkInterfaceId"):
                interface_ids.append(details["networkInterfaceId"])
    if not interface_ids:
        raise ECSDiscoveryError("Could not find the running task network interface")

    ec2 = aws_session.client("ec2", region_name=application.aws_region, config=aws_config)
    interfaces = ec2.describe_network_interfaces(NetworkInterfaceIds=interface_ids)
    for interface in interfaces.get("NetworkInterfaces", []):
        public_ip = interface.get("Association", {}).get("PublicIp")
        if public_ip:
            return f"http://{public_ip}:{application.container_port}{application.health_path}"
    raise ECSDiscoveryError("The running task has no public IP address")


async def check_health(application: Any) -> tuple[bool, str]:
    try:
        url = await asyncio.to_thread(_current_task_url, application)
    except Exception as exc:
        return False, f"Could not discover an ECS task address ({exc.__class__.__name__})"

    deadline = asyncio.get_running_loop().time() + settings.healthcheck_timeout_seconds
    last_error = "No health response received"
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                response = await client.get(url)
                if 200 <= response.status_code < 300:
                    return True, f"Health check returned HTTP {response.status_code}"
                last_error = f"Health check returned HTTP {response.status_code}"
            except httpx.HTTPError as exc:
                last_error = f"Health check request failed ({exc.__class__.__name__})"
            await asyncio.sleep(10)
    return False, f"Health check did not succeed within {settings.healthcheck_timeout_seconds}s. {last_error}"
