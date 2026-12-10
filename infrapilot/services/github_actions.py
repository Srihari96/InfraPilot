"""Verify a release tag, dispatch its workflow, and wait for that run."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from infrapilot.config import settings


class GitHubActionsError(RuntimeError):
    """GitHub rejected a request or the requested run could not be verified."""


class ReleaseTagNotFound(GitHubActionsError):
    """The requested version is not an existing tag in the application repository."""


@dataclass(frozen=True)
class WorkflowResult:
    run_id: int
    run_url: str
    conclusion: str
    deploy_job_skipped: bool


class GitHubActionsClient:
    def __init__(self, token: str):
        self._client = httpx.AsyncClient(
            base_url=settings.github_api_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def ensure_tag_exists(self, owner: str, repository: str, version: str) -> None:
        response = await self._client.get(
            f"/repos/{quote(owner, safe='')}/{quote(repository, safe='')}"
            f"/git/ref/tags/{quote(version, safe='')}"
        )
        if response.status_code == 404:
            raise ReleaseTagNotFound(f"Tag '{version}' does not exist in {owner}/{repository}")
        self._raise_for_error(response, "verify release tag")

    async def dispatch_and_wait(
        self,
        *,
        owner: str,
        repository: str,
        workflow_id: str,
        ref: str,
        version: str,
    ) -> WorkflowResult:
        owner_path = quote(owner, safe="")
        repository_path = quote(repository, safe="")
        workflow_path = quote(workflow_id, safe="")
        workflow_url = f"/repos/{owner_path}/{repository_path}/actions/workflows/{workflow_path}"
        requested_at = datetime.now(timezone.utc)

        dispatch = await self._client.post(
            f"{workflow_url}/dispatches",
            json={"ref": ref, "inputs": {"version": version}},
        )
        if dispatch.status_code != 204:
            raise GitHubActionsError(
                f"GitHub rejected workflow dispatch (HTTP {dispatch.status_code})"
            )

        run = await self._find_run(workflow_url, ref, requested_at)
        run_id = int(run["id"])
        run_url = str(run.get("html_url", ""))
        run_detail = run
        deadline = asyncio.get_running_loop().time() + settings.github_workflow_timeout_seconds

        while run_detail.get("status") != "completed":
            if asyncio.get_running_loop().time() >= deadline:
                raise GitHubActionsError(f"Timed out waiting for GitHub Actions run {run_id}")
            await asyncio.sleep(6)
            response = await self._client.get(
                f"/repos/{owner_path}/{repository_path}/actions/runs/{run_id}"
            )
            self._raise_for_error(response, "read workflow run status")
            run_detail = response.json()

        conclusion = str(run_detail.get("conclusion") or "unknown")
        deploy_job_skipped = False
        if conclusion == "success":
            jobs_response = await self._client.get(
                f"/repos/{owner_path}/{repository_path}/actions/runs/{run_id}/jobs",
                params={"per_page": 100},
            )
            self._raise_for_error(jobs_response, "read workflow jobs")
            jobs = jobs_response.json().get("jobs", [])
            deploy_jobs = [job for job in jobs if "deploy" in str(job.get("name", "")).casefold()]
            deploy_job_skipped = bool(deploy_jobs) and all(
                job.get("conclusion") == "skipped" for job in deploy_jobs
            )

        return WorkflowResult(
            run_id=run_id,
            run_url=run_url,
            conclusion=conclusion,
            deploy_job_skipped=deploy_job_skipped,
        )

    async def _find_run(
        self,
        workflow_url: str,
        ref: str,
        requested_at: datetime,
    ) -> dict[str, object]:
        deadline = asyncio.get_running_loop().time() + settings.github_run_lookup_timeout_seconds
        earliest = requested_at - timedelta(seconds=15)
        while asyncio.get_running_loop().time() < deadline:
            response = await self._client.get(
                f"{workflow_url}/runs",
                params={"event": "workflow_dispatch", "branch": ref, "per_page": 20},
            )
            self._raise_for_error(response, "find dispatched workflow run")
            candidates = []
            for run in response.json().get("workflow_runs", []):
                try:
                    created_at = datetime.fromisoformat(
                        str(run["created_at"]).replace("Z", "+00:00")
                    )
                except (KeyError, ValueError):
                    continue
                if created_at >= earliest and run.get("event") == "workflow_dispatch":
                    candidates.append(run)
            if candidates:
                return max(candidates, key=lambda item: item.get("created_at", ""))
            await asyncio.sleep(3)
        raise GitHubActionsError("Workflow was dispatched, but its run was not found")

    @staticmethod
    def _raise_for_error(response: httpx.Response, action: str) -> None:
        if response.is_error:
            raise GitHubActionsError(f"Could not {action} (HTTP {response.status_code})")
