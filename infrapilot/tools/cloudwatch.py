"""Read recent error-like CloudWatch events for a registered application."""

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from botocore.config import Config
from pydantic import BaseModel, ConfigDict, Field

from infrapilot.services.aws_session import create_aws_session
from infrapilot.tools.common import find_application


ERROR_FILTER_PATTERN = (
    "?ERROR ?Error ?error ?Exception ?exception ?Traceback ?traceback "
    "?CRITICAL ?critical ?Failed ?failed ?Failure ?failure ?FAILURE "
    "?Timeout ?timeout ?Unable ?unable ?Simulated ?simulated"
)


class SearchCloudWatchLogsInput(BaseModel):
    """Bounded arguments for searching one registered application's error logs."""

    model_config = ConfigDict(extra="forbid")

    application_name: str = Field(
        min_length=1,
        max_length=100,
        description="Registered application name or alias, for example payment-api.",
    )
    lookback_minutes: int = Field(
        default=30,
        ge=1,
        le=1440,
        description="How far back to search, from 1 minute to 24 hours; defaults to 30.",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=50,
        description="Maximum number of recent matching events to return; defaults to 25.",
    )


async def search_cloudwatch_logs(
    application_name: str,
    lookback_minutes: int = 30,
    limit: int = 25,
) -> dict[str, Any]:
    """Return recent error-like log events without accepting AWS resource names from the model."""
    arguments = SearchCloudWatchLogsInput(
        application_name=application_name.strip(),
        lookback_minutes=lookback_minutes,
        limit=limit,
    )
    application = await find_application(arguments.application_name)

    def read_events() -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        logs = create_aws_session().client(
            "logs",
            region_name=application.aws_region,
            config=Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 2}),
        )
        response = logs.filter_log_events(
            logGroupName=application.cloudwatch_log_group,
            startTime=now_ms - arguments.lookback_minutes * 60 * 1000,
            endTime=now_ms,
            filterPattern=ERROR_FILTER_PATTERN,
            limit=arguments.limit,
            startFromHead=False,
        )
        events = [
            {
                "timestamp": datetime.fromtimestamp(
                    event["timestamp"] / 1000, tz=timezone.utc
                ).isoformat(),
                "log_stream": event.get("logStreamName", ""),
                "message": event.get("message", "")[:3000],
            }
            for event in response.get("events", [])
        ]
        return {
            "application": application.name,
            "region": application.aws_region,
            "log_group": application.cloudwatch_log_group,
            "lookback_minutes": arguments.lookback_minutes,
            "status": "events_found" if events else "no_matching_error_events",
            "event_count": len(events),
            "more_matching_events": "nextToken" in response,
            "events": events,
        }

    return await asyncio.to_thread(read_events)
