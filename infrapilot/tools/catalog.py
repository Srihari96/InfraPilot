"""The allowlist that connects model-visible schemas to Python handlers."""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pydantic import BaseModel
from langchain_core.tools import StructuredTool
from langchain_core.runnables import RunnableConfig

from infrapilot.tools.deploy import DeployReleaseInput, deploy_release
from infrapilot.tools.cloudwatch import SearchCloudWatchLogsInput, search_cloudwatch_logs
from infrapilot.tools.ecs import InspectEcsServiceInput, inspect_ecs_service
from infrapilot.tools.runbooks import SearchRunbooksInput, search_runbooks
from infrapilot.tools.rollback import ProposeRollbackInput, propose_rollback


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[..., Awaitable[dict[str, Any]]]

    def as_langchain_tool(self) -> StructuredTool:
        """Adapt this allowlisted definition to the tool object LangGraph executes."""

        async def invoke(config: RunnableConfig, **arguments: Any) -> dict[str, Any]:
            validated = self.input_model.model_validate(arguments)
            values = validated.model_dump()
            if self.name == "propose_rollback":
                values["thread_id"] = config["configurable"]["thread_id"]
            return await self.handler(**values)

        return StructuredTool.from_function(
            coroutine=invoke,
            name=self.name,
            description=self.description,
            args_schema=self.input_model,
            infer_schema=False,
        )


TOOL_CATALOG: dict[str, ToolDefinition] = {
    "inspect_ecs_service": ToolDefinition(
        name="inspect_ecs_service",
        description="Read ECS status, task counts, rollout state, and recent events for a registered application.",
        input_model=InspectEcsServiceInput,
        handler=inspect_ecs_service,
    ),
    "search_cloudwatch_logs": ToolDefinition(
        name="search_cloudwatch_logs",
        description=(
            "Search recent error-like CloudWatch events for a registered application. "
            "Use this for failures, exceptions, timeouts, or suspected application errors. "
            "Defaults to the latest 30 minutes; AWS log group and region come from the registry."
        ),
        input_model=SearchCloudWatchLogsInput,
        handler=search_cloudwatch_logs,
    ),
    "search_runbooks": ToolDefinition(
        name="search_runbooks",
        description=(
            "Retrieve the most relevant runbook sections for a registered application and "
            "incident description. Use during investigations to get troubleshooting guidance; "
            "the result includes source title and section for citation."
        ),
        input_model=SearchRunbooksInput,
        handler=search_runbooks,
    ),
    "deploy_release": ToolDefinition(
        name="deploy_release",
        description=(
            "Deploy a specific existing Git tag for a registered application by dispatching and "
            "monitoring its GitHub Actions workflow, then checking the application health endpoint. "
            "Use only when the user explicitly asks to deploy that exact version."
        ),
        input_model=DeployReleaseInput,
        handler=deploy_release,
    ),
    "propose_rollback": ToolDefinition(
        name="propose_rollback",
        description=(
            "Find the previous distinct successful release for a registered application and "
            "pause the graph for approval. Use for an explicit rollback-to-previous request. "
            "Deployment starts only when an authorized human resumes the interrupted graph."
        ),
        input_model=ProposeRollbackInput,
        handler=propose_rollback,
    ),
}

LANGCHAIN_READ_TOOLS = [
    definition.as_langchain_tool()
    for name, definition in TOOL_CATALOG.items()
    if name not in {"deploy_release", "propose_rollback"}
]
LANGCHAIN_DEPLOY_TOOLS = [
    *LANGCHAIN_READ_TOOLS,
    TOOL_CATALOG["deploy_release"].as_langchain_tool(),
]
LANGCHAIN_ROLLBACK_TOOLS = [
    *LANGCHAIN_READ_TOOLS,
    TOOL_CATALOG["propose_rollback"].as_langchain_tool(),
]
