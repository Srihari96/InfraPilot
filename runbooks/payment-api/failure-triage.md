# Payment API Failure Triage

## Scope

Use this runbook when a user reports that `payment-api` is failing, especially after
calling the demo `GET /trigger-error` endpoint. The demo intentionally returns HTTP 500
and writes a randomly selected error code and message to the application log.

The `GET /health` endpoint only reports that the FastAPI process is responding. A healthy
`/health` result does not mean that every business endpoint succeeded. The demo service
does not connect to a real database, payment gateway, authorization service, or ledger.

## Triage steps

1. Ask which endpoint failed and approximately when, if the report does not include that
   information.
2. Check the ECS service status, desired and running task counts, rollout state, and recent
   service events.
3. Search the payment API CloudWatch log group for recent error events around the reported
   time. Correlate the event timestamp and error code with the user's report.
4. If the only error is from a deliberate `/trigger-error` request, explain that the demo
   endpoint is designed to return HTTP 500. Check `/health` separately to confirm the
   process is responding.
5. If errors occur on other endpoints or continue without deliberate triggers, summarize
   the observed log evidence and ECS state. Do not claim a real external dependency failed;
   those dependencies are simulated in this sample service.

## Demo error code guide

- `PAY-DB-001`: simulated database connection timeout. The sample service has no database
  integration; treat this as a generated test error.
- `PAY-GW-002`: simulated payment gateway timeout. The sample service has no gateway
  integration; treat this as a generated test error.
- `PAY-AUTH-003`: simulated authorization service response error. The sample service has
  no authorization integration; treat this as a generated test error.
- `PAY-LIMIT-004`: simulated rate limit error. Look for repeated deliberate test requests
  before describing it as persistent behavior.
- `PAY-LEDGER-005`: simulated ledger write error. The sample service has no ledger
  integration; treat this as a generated test error.

## Safety

Use logs and ECS status as evidence. Do not deploy, restart, scale, roll back, or change AWS
resources based only on this runbook. Ask for explicit authorization before taking an
operational action.
