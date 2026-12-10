"""HTTP contracts: validate requests at the API boundary."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

class RollbackApprovalView(BaseModel):
    id: UUID
    application_name: str
    current_version: str | None
    target_version: str
    status: str
    reason: str
    requested_by: str
    decided_by: str | None
    decision_note: str | None
    execution_details: str | None
    created_at: datetime
    decided_at: datetime | None


class RollbackDecision(BaseModel):
    decision_note: str | None = Field(default=None, max_length=1000)


class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    aliases: list[str] = Field(default_factory=list)
    github_owner: str = Field(min_length=1, max_length=100)
    github_repo: str = Field(min_length=1, max_length=100)
    workflow_id: str = Field(default="build-push-ecr.yml", max_length=200)
    dispatch_ref: str = Field(default="main", max_length=200)
    ecs_cluster: str = Field(min_length=1, max_length=200)
    ecs_service: str = Field(min_length=1, max_length=200)
    aws_region: str = Field(default="ap-southeast-2", max_length=40)
    environment: str = Field(default="production", max_length=100)
    cloudwatch_log_group: str = Field(min_length=1, max_length=512)
    container_port: int = Field(default=8000, ge=1, le=65535)
    health_path: str = Field(default="/health", min_length=1, max_length=512)

    @field_validator("health_path")
    @classmethod
    def health_path_is_absolute(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("health_path must start with '/'")
        return value


class ApplicationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    aliases: list[str]
    github_owner: str
    github_repo: str
    workflow_id: str
    dispatch_ref: str
    ecs_cluster: str
    ecs_service: str
    aws_region: str
    environment: str
    cloudwatch_log_group: str
    container_port: int
    health_path: str
    enabled: bool
    created_at: datetime


class CommandRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=2000)


class AgentCommandResponse(BaseModel):
    answer: str
    tools_used: list[str]
    tool_rounds: int
    approval_required: bool = False
    approval_id: str | None = None
    approval_url: str | None = None
    current_version: str | None = None
    target_version: str | None = None
