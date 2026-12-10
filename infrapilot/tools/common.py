"""Shared lookup for tool calls that may target registered applications."""

from sqlalchemy import select

from infrapilot.database import SessionLocal
from infrapilot.models import Application


async def find_application(name: str) -> Application:
    """Resolve a user-facing name or alias using the trusted application registry."""
    requested_name = name.casefold().strip()
    async with SessionLocal() as database:
        applications = await database.scalars(
            select(Application).where(Application.enabled.is_(True))
        )
        for application in applications:
            if requested_name == application.name.casefold():
                return application
            if requested_name in {alias.casefold() for alias in application.aliases}:
                return application
    raise ValueError("Application is not registered or is disabled")
