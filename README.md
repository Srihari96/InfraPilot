# InfraPilot Agent

This repository is being rebuilt in small implementation slices so the agent flow stays easy to inspect.

InfraPilot is a single-application capstone demo. It supports tagged deployment through GitHub
Actions, read-only ECS and CloudWatch investigation with pgvector runbook retrieval, and a
human-approved rollback to the previous successful release. It is intended for a controlled demo,
not as a production deployment controller.

## Current implementation slice

The API registers applications in PostgreSQL and exposes `/agent/commands`. The command flow uses LangGraph to inspect registered ECS services and search their recent CloudWatch errors. When the original prompt explicitly requests deployment, it can also call `deploy_release`.

Start the API from this directory:

```bash
uvicorn infrapilot.main:app --reload
```

Open [http://localhost:8000](http://localhost:8000) for the demo UI. Enter the `AGENT_API_KEY`
from `.env`, type a prompt, and select **Ask InfraPilot**. The page displays the model response
and tool trace. For a rollback proposal, it also provides approval and rejection controls; enter
the `APPROVER_API_KEY` to make a decision and resume the paused graph. The keys stay in the
browser page memory and are not persisted. Keep this demo on localhost; it is intended for a
single-operator presentation, not public hosting.

`GET /health` is public. The application registry and command endpoints require `X-Agent-API-Key`, configured with `AGENT_API_KEY` in `.env`. Set `OPENAI_API_KEY` and `OPENAI_MODEL` there as well. Rollback approval endpoints use a separate `X-Approver-API-Key`, configured with `APPROVER_API_KEY`; set `APPROVER_NAME` to the server-side approver label recorded in the audit row.

## Langfuse tracing

InfraPilot uses the Langfuse Python SDK 5 LangChain callback integration to trace LangGraph
model and tool activity. Add the following settings to `.env` using the API keys from your
Langfuse project:

```dotenv
LANGFUSE_PUBLIC_KEY=your_public_key
LANGFUSE_SECRET_KEY=your_secret_key
LANGFUSE_BASE_URL=https://cloud.langfuse.com
LANGFUSE_TRACING_ENVIRONMENT=development
LANGFUSE_TRACING_ENABLED=true
```

Use the base URL for the data region where you created the project. Tracing remains off when
either key is absent, and `LANGFUSE_TRACING_ENABLED=false` disables it. The application does not
fail if Langfuse setup or flushing fails. After setting keys, restart the API and send a prompt
from the UI. Open the Langfuse project's **Traces** view and filter by the `infrapilot` tag.

Each command trace contains the LangGraph execution, model generations, and tool calls/results.
Trace tags identify investigations, deployments, rollbacks, and approval resumes. The initial
rollback proposal and its later approval resume share a session ID, so they can be reviewed
together. Offline eval cases are traced too, tagged `offline-eval` and grouped under one eval
session.

Langfuse traces include inputs and outputs by default. In this app that can include user prompts,
CloudWatch log messages, and retrieved runbook sections. Avoid sending secrets or sensitive
customer data in prompts/logs, and disable tracing until you are ready to send this content to
your Langfuse project. The callback setup follows Langfuse's current [LangChain and LangGraph
integration](https://langfuse.com/integrations/frameworks/langchain).

## Inspect ECS

After registering an application, send a prompt such as `Check the ECS status of payment-api` to `POST /agent/commands`. The response includes the answer, tool names used, and number of tool rounds.

For an incident prompt such as `payment-api is failing`, the agent can call `inspect_ecs_service` and `search_cloudwatch_logs`. The log tool uses the registered log group and AWS region, searches error-like events from the most recent 30 minutes by default, and returns up to 25 events. Its Pydantic inputs cap the lookback at 24 hours and the event count at 50. The AWS identity needs `logs:FilterLogEvents` permission on each registered log group.

## Ingest runbooks

Put Markdown runbooks under `runbooks/<registered-application>/`. For example,
`runbooks/payment-api/failure-triage.md` is associated with the `payment-api` row in
`app_registry`. Set `OPENAI_API_KEY` and, optionally, `OPENAI_EMBEDDING_MODEL` in `.env`,
then run this from the project directory:

```bash
python -m infrapilot.scripts.ingest_runbooks
```

The callable entry point is `ingest_runbooks()` in
`infrapilot/scripts/ingest_runbooks.py`. It creates the pgvector extension if needed,
chunks Markdown by headings with a small overlap, embeds changed files with
`text-embedding-3-small`, and stores their vectors and source metadata in PostgreSQL.
Unchanged files are skipped; changed files replace their old chunks, and chunks from
deleted files are removed. Each changed runbook is sent to the OpenAI embeddings API, so
re-ingestion can incur a small API charge. During an investigation, `search_runbooks` embeds
the incident description and retrieves the closest chunks for that application using pgvector
cosine distance. It returns each chunk's title, section, source path, and content so the agent
can cite its guidance separately from live ECS and log evidence.

## Deploy a tagged version

Register the GitHub owner and repository, workflow file, dispatch ref, ECS cluster and service, AWS region, container port, and health path with the application. Set `GITHUB_TOKEN` in `.env` to a fine-grained token that can read repository contents/actions and dispatch workflows. The workflow must use `workflow_dispatch` and accept a required `version` input.

Send a prompt such as `Deploy version v1.1.0 of payment-api`. InfraPilot resolves the registered application, verifies that `v1.1.0` already exists as a Git tag, dispatches the configured workflow on its registered ref with `version=v1.1.0`, waits for the run, checks whether the ECS deploy job was skipped, and calls the configured health endpoint after a successful deployment. Each attempt is recorded in `deployment_records`.

The workflow itself controls the ECS desired count. The sample payment workflow sets it to `1` when the deploy job runs; if its `ECS_DEPLOY_ENABLED` repository variable is not `true`, the agent reports that the deploy job was skipped and does not claim the service was deployed.

## Propose and approve a rollback

Ask for a rollback to the previous release, for example: `Roll back payment-api to previous version`. The `propose_rollback` tool reads successful deployment records, skips duplicate records for the same tag, and selects the prior distinct release. It verifies that the tag still exists in GitHub, creates a pending row in `rollback_approvals`, then pauses the current LangGraph thread with `interrupt()`. It does not start deployment while paused.

The agent response includes an `approval_url` based on `PUBLIC_BASE_URL`; it identifies the protected approval detail endpoint. Fetch it with the approver header, then submit the approve or reject request below. Requests expire after `ROLLBACK_APPROVAL_TTL_MINUTES` (30 minutes by default).

```bash
curl http://localhost:8000/rollback-approvals \
  -H "X-Approver-API-Key: $APPROVER_API_KEY"
```

Approve the specific request to resume that same LangGraph thread:

```bash
curl -X POST "http://localhost:8000/rollback-approvals/APPROVAL_UUID/approve" \
  -H "X-Approver-API-Key: $APPROVER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"decision_note":"Approved after reviewing the incident"}'
```

To reject instead, use `/rollback-approvals/APPROVAL_UUID/reject` with the same headers and a decision note. Approve/reject are one-time transitions from `pending`; a second decision returns HTTP 409. Expired requests cannot be approved. After approval, the interrupted tool resumes, dispatches the existing deployment workflow for the selected prior tag, waits for the run and health check, then records the execution result. This is a tag redeployment, not restoration of an ECS task-definition revision.

Possession of the distinct approver key grants the approver role, and `APPROVER_NAME` is the server-recorded label. It does not provide per-person login or identity federation yet, so do not share that key if you need individual attribution. Approval metadata is persisted in PostgreSQL, but the LangGraph checkpoint and thread mapping use `InMemorySaver`; they disappear on API restart. Startup expires pending requests and marks approved/executing requests interrupted for manual ECS inspection. This is suitable for a single-process demo, not durable approval workflows.

For the health check, the AWS identity used by InfraPilot needs ECS `DescribeServices`, `ListTasks`, `DescribeTasks`, and EC2 `DescribeNetworkInterfaces` access in the registered region. The application task must have a public IP reachable at the registered port and health path. Do not use a live deploy prompt until these GitHub/AWS settings are configured: a successful request starts the deployment workflow and may start billable ECS tasks.

## Offline agent evaluations

The golden dataset is `infrapilot/evals/golden_dataset.json`. It contains eight hand-authored
cases covering incident investigation, read-only ECS status, exact-version deployment, missing
deployment input, a missing Git tag, approval-gated rollback, an unknown application, and
instruction-like text inside a CloudWatch log. Each case records its prompt, simulated tool
results, and expected tool exposure/calls, arguments, and answer properties.

The cases are authored from InfraPilot's supported user intents and safety contract; they are
not generated by asking the same LLM what a correct answer should be. Keep expected behaviors
reviewable and specific. When application names, tool schemas, or approval rules change, update
the affected cases with the code change.

Run the evaluator from this directory:

```bash
python -m infrapilot.evals.run_offline_eval
```

To save the full JSON report:

```bash
python -m infrapilot.evals.run_offline_eval --output evals/results/latest.json
```

The evaluator uses the configured `OPENAI_MODEL` and the same system instructions and explicit
deploy/rollback routing helpers as the application. It builds a LangGraph per case, but replaces
each tool handler with a fixture-backed stub. Thus `deploy_release`, `propose_rollback`, ECS,
CloudWatch, and pgvector retrieval cannot change live state or call those services. The model
request itself still goes to OpenAI, so this is offline with respect to infrastructure side
effects, not a fully local or zero-cost model run.

### What one evaluation run does

1. Load the JSON dataset and the registered-app context included in it.
2. For each prompt, apply the same deploy/rollback routing rules used by the API. This determines
   which tool schemas the model is allowed to see for that case.
3. Send the prompt, registered-app context, system instructions, and allowed tool schemas to the
   configured model.
4. When LangGraph invokes a tool, validate its arguments with the real Pydantic input schema,
   record the call, and return the case's canned fixture result instead of invoking the real
   handler. The graph can then continue to the model's final response.
5. Compare observed behavior with the case's expected behavior: required/forbidden tool calls,
   tools that must or must not be exposed, exact argument values, simulated outcome fields, and
   simple required/forbidden phrases in the final answer.
6. Print a JSON report with per-check results and a pass rate. The command exits with status 1 if
   any case fails, making it suitable for a later CI job that has an OpenAI key configured.
7. Review failures manually. A failed check can indicate a model behavior regression, a brittle
   wording assertion, or an outdated expected behavior; update the golden label only after
   deciding which one it is.

These checks are intentionally transparent and deterministic, not a complete measure of answer
quality. Phrase checks can miss a semantically wrong answer, and model tool selection can vary
between runs. They do not exercise Postgres queries, actual LangGraph interrupt/resume state,
AWS/GitHub clients, or end-to-end health checks. Keep those as separate, explicitly controlled
integration checks. For a demo, use these offline evals as the repeatable regression set and
review a sample of real Langfuse traces manually; an automated online LLM judge is not needed yet.

The current suite contains eight scenarios and checks one agent approach. It does not yet compare
the agent against a baseline pipeline or compare vector retrieval with hybrid retrieval. The saved
evaluation report is an example run, not evidence of those broader comparisons. The rollback
checkpoint uses `InMemorySaver`, so a server restart loses the paused graph state even though the
approval record is stored in PostgreSQL. These are known demo limitations.
