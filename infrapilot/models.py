"""Database record describing one service that InfraPilot may operate on."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Application(Base):
    __tablename__ = "app_registry"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    github_owner: Mapped[str] = mapped_column(String(100))
    github_repo: Mapped[str] = mapped_column(String(100))
    workflow_id: Mapped[str] = mapped_column(String(200), default="build-push-ecr.yml")
    dispatch_ref: Mapped[str] = mapped_column(String(200), default="main")
    ecs_cluster: Mapped[str] = mapped_column(String(200))
    ecs_service: Mapped[str] = mapped_column(String(200))
    aws_region: Mapped[str] = mapped_column(String(40), default="ap-southeast-2")
    environment: Mapped[str] = mapped_column(String(100), default="production")
    cloudwatch_log_group: Mapped[str] = mapped_column(String(512))
    container_port: Mapped[int] = mapped_column(Integer, default=8000)
    health_path: Mapped[str] = mapped_column(String(512), default="/health")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class DeploymentRecord(Base):
    __tablename__ = "deployment_records"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    application_id: Mapped[UUID] = mapped_column(ForeignKey("app_registry.id"), index=True)
    version: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(40), default="requested")
    workflow_run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    workflow_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    health_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class RollbackApproval(Base):
    """Auditable human decision for deploying a previously tagged release."""

    __tablename__ = "rollback_approvals"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    application_id: Mapped[UUID] = mapped_column(ForeignKey("app_registry.id"), index=True)
    target_version: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(40), default="pending", index=True)
    reason: Mapped[str] = mapped_column(Text)
    requested_by: Mapped[str] = mapped_column(String(100), default="agent")
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    execution_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunbookChunk(Base):
    __tablename__ = "runbook_chunks"
    __table_args__ = (UniqueConstraint("source_path", "chunk_index"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    application_id: Mapped[UUID] = mapped_column(ForeignKey("app_registry.id"), index=True)
    source_path: Mapped[str] = mapped_column(String(512), index=True)
    source_hash: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(300))
    section: Mapped[str] = mapped_column(String(300))
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(1536))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
