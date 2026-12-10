"""Retrieve application-scoped runbook chunks using pgvector cosine distance."""

from typing import Any

from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from infrapilot.config import settings
from infrapilot.database import SessionLocal
from infrapilot.models import RunbookChunk
from infrapilot.tools.common import find_application


class SearchRunbooksInput(BaseModel):
    """Arguments for retrieving operational guidance for an incident."""

    model_config = ConfigDict(extra="forbid")

    application_name: str = Field(
        min_length=1,
        max_length=100,
        description="Registered application name or alias, such as payment-api.",
    )
    incident_description: str = Field(
        min_length=3,
        max_length=1500,
        description="Short description of the reported symptoms or relevant log errors.",
    )
    top_k: int = Field(
        default=4,
        ge=1,
        le=8,
        description="Maximum number of relevant runbook sections to return; defaults to 4.",
    )


async def search_runbooks(
    application_name: str,
    incident_description: str,
    top_k: int = 4,
) -> dict[str, Any]:
    """Embed an incident description and return its nearest registered-app runbook chunks."""
    arguments = SearchRunbooksInput(
        application_name=application_name.strip(),
        incident_description=incident_description.strip(),
        top_k=top_k,
    )
    application = await find_application(arguments.application_name)
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    try:
        embedding_response = await client.embeddings.create(
            model=settings.openai_embedding_model,
            input=arguments.incident_description,
        )
        query_embedding = embedding_response.data[0].embedding
    finally:
        await client.close()

    distance = RunbookChunk.embedding.cosine_distance(query_embedding).label("distance")
    async with SessionLocal() as session:
        matches = await session.execute(
            select(RunbookChunk, distance)
            .where(RunbookChunk.application_id == application.id)
            .order_by(distance)
            .limit(arguments.top_k)
        )
        results = [
            {
                "title": chunk.title,
                "section": chunk.section,
                "source_path": chunk.source_path,
                "similarity": round(1 - float(distance_value), 4),
                "content": chunk.content,
            }
            for chunk, distance_value in matches
        ]

    return {
        "application": application.name,
        "query": arguments.incident_description,
        "status": "matches_found" if results else "no_runbooks_ingested",
        "match_count": len(results),
        "matches": results,
    }
