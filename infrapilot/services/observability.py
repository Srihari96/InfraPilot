"""Optional Langfuse tracing shared by the API and offline eval runner."""

import logging
from typing import Any

from langfuse import Langfuse
from langfuse.langchain import CallbackHandler

from infrapilot.config import settings

logger = logging.getLogger(__name__)
_client: Langfuse | None = None


def initialize_langfuse() -> bool:
    """Create the process-wide Langfuse client when tracing is configured."""
    global _client

    if not settings.langfuse_tracing_enabled:
        return False
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        return False
    if _client is not None:
        return True

    try:
        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_base_url,
            environment=settings.langfuse_tracing_environment,
            tracing_enabled=True,
        )
    except Exception:
        logger.exception("Langfuse initialization failed; continuing without tracing")
        return False
    return True


def langfuse_trace_config(
    *,
    session_id: str,
    name: str,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Return LangChain callback config or an empty mapping when tracing is disabled."""
    if not initialize_langfuse():
        return {}

    try:
        handler = CallbackHandler()
    except Exception:
        logger.exception("Langfuse callback setup failed; continuing without tracing")
        return {}
    return {
        "callbacks": [handler],
        "run_name": name,
        "metadata": {
            "langfuse_session_id": session_id,
            "langfuse_tags": ["infrapilot", *(tags or [])],
        },
    }


def flush_langfuse() -> None:
    """Flush queued observations during API shutdown or after short eval runs."""
    if _client is None:
        return
    try:
        _client.flush()
    except Exception:
        logger.exception("Could not flush Langfuse observations")
