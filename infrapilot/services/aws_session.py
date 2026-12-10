"""Create AWS sessions from configured local keys or the named CLI profile."""

import boto3

from infrapilot.config import settings


def create_aws_session() -> boto3.Session:
    """Prefer explicit .env credentials when present; otherwise use AWS_PROFILE."""
    if settings.aws_cli_access_key and settings.aws_cli_secret_key:
        return boto3.Session(
            aws_access_key_id=settings.aws_cli_access_key,
            aws_secret_access_key=settings.aws_cli_secret_key,
        )
    return boto3.Session(profile_name=settings.aws_profile or None)
