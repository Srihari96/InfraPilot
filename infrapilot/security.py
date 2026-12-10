"""Small API-key gate for this single-operator learning harness."""

import secrets

from fastapi import Header, HTTPException, status

from infrapilot.config import settings


async def require_agent_key(x_agent_api_key: str | None = Header(default=None)) -> None:
    if not settings.agent_api_key:
        raise HTTPException(status_code=503, detail="Set AGENT_API_KEY in .env")
    if not x_agent_api_key or not secrets.compare_digest(
        x_agent_api_key, settings.agent_api_key
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")


async def require_approver_key(
    x_approver_api_key: str | None = Header(default=None),
) -> None:
    """Authorize approval actions with a separate server-configured credential."""
    if not settings.approver_api_key:
        raise HTTPException(status_code=503, detail="Set APPROVER_API_KEY in .env")
    if not x_approver_api_key or not secrets.compare_digest(
        x_approver_api_key, settings.approver_api_key
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid approver key")
