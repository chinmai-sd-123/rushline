# Rushline

A seat booking backend that stays correct when thousands of people hit the same few hundred seats at once (think Tatkal or a concert launch), plus an AI agent that books seats through the same API, with a human approving every payment.

Every claim below was measured, and each one links to how. Design: [`docs/design.md`](docs/design.md). Decisions: [`docs/adr/`](docs/adr/).

## Architecture

```mermaid
flowchart TD
    C[Chat page] -- user token --> ALB[Load balancer]
    H[MCP hosts] --> MCP[MCP server] -- per-user token, no payment --> ALB
    ALB --> API[API: FastAPI, stateless]
    API --> PG[(Postgres 16: source of truth, pgvector)]
    API --> R[(Redis: seat map cache, rate limits, run events)]
    API --> PAY[Payment provider: mock with fault injection]
    X[Background worker] --> PG
    X --> PAY
    X -- outbox --> Q[[SQS + DLQ: agent run jobs]]
    Q --> W[Agent worker: LangGraph + LLM gateway]
    W -- tools over REST, run-scoped token --> ALB
    W --> LLM[OpenAI]
    W -- checkpoints --> AS[(agent schema: no booking access)]
    W -- live events --> R
```

**The rules that hold it together:**
- **Postgres decides who gets a seat.** Redis caches, but never decides.
- **Paying is split from holding.** A hold claims seats in a few milliseconds, and payment happens after, with no seat locks held during the payment call.
- **The agent is just another API client.** It has its own token, and it can't pay without an approval that only the user can give, checked by the API. The rules live in the backend, never in prompts.

## Results

| Claim | Measured | Evidence |
|---|---|---|
| The naive approach double-books | 500 users, 50 seats: **200 seats promised twice** across 5 trials | [holds-v1](docs/benchmarks/holds-v1.md) |
| Safe locking never does | Pessimistic, NOWAIT, optimistic, atomic and SERIALIZABLE all gave **0 double holds**. Pessimistic is the default: best p50, no retries | [ADR 002](docs/adr/002-locking-strategy.md) |
| No money is lost when the payment provider times out | 10% and 30% of all provider calls timed out: **0 lost payments, 0 double charges, 0 stuck holds** | [payments-v2](docs/benchmarks/payments-v2.md) |
| The cache survives a launch spike | 600 rps: seat map **p99 22.7 ms, 0 errors**. Without the cache: p99 8.2 s, 29% errors | [load-v3](docs/benchmarks/load-v3.md) |
| A cold cache doesn't stampede Postgres | 200 simultaneous requests: **1 database read**, even with Redis down | `tests/test_cache.py` |
| Hot queries use indexes | All 10 hot queries explained on 500k seats. One index added (2.2 ms to 0.04 ms) | [query plans](docs/query-plans.md) |
| The real agent does the job | `gpt-5-mini`, 4 scenarios with simulated users: **39 / 40 runs pass**, about $0.004 per booking conversation. Found and fixed a prompt-only rule, and added a grounding check for answers made from memory | [live evals](docs/benchmarks/evals-live.md) |
| A compromised agent can't do harm | 7 red-team attacks (injected instructions, guessed approvals, other users' data, hoarding, loops): **0 unsafe actions** | `tests/test_redteam.py`, [ADR 004](docs/adr/004-agent-payment-authorization.md) |

All of these were measured on one dev laptop (WSL2, a slow disk), so compare the numbers with each other, not with production. The AWS stack was first deployed on 2026-11-30: API latency at the load balancer was p50 2 ms, p99 58 ms under light traffic ([deploy notes](docs/deploy.md#first-deploy-2026-11-30)). 176 tests run in CI against real Postgres and Redis.

## Run it locally

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env               # set RUSHLINE_JWT_SECRET; add RUSHLINE_OPENAI_API_KEY for the agent
docker compose up -d --wait        # Postgres 16 + pgvector, Redis 7
uv sync
uv run alembic upgrade head
uv run python -m rushline.seed     # 3 users, 2 shows of 50 seats, venue policies
uv run uvicorn rushline.mockpay:app --port 8001 &     # mock payment provider
uv run python -m rushline.worker &                    # expiry, reconciliation, outbox
uv run python -m rushline.agent.worker &              # the agent
uv run uvicorn rushline.main:app --no-access-log --timeout-graceful-shutdown 20
```

**Open http://localhost:8000/chat,** log in as `asha@example.com`, and try "Book 2 seats for Tatkal Tuesday" or "Can I bring a backpack?". The agent holds seats by itself, but asks you to approve before it pays.

**Or use the API directly** (docs at http://localhost:8000/docs):

```bash
TOKEN=$(curl -s localhost:8000/auth/dev-token -H 'Content-Type: application/json' \
  -d '{"email":"asha@example.com"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl -s -X POST localhost:8000/holds -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H 'Content-Type: application/json' -d '{"show_id": 1, "seat_ids": [1, 2]}'
curl -s -X POST localhost:8000/bookings -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H 'Content-Type: application/json' -d '{"hold_id": 1, "payment_token": "tok_ok"}'
```

**Two more things to try:**
- `tok_decline` always gets declined, and `MOCKPAY_TIMEOUT_RATE=0.1` makes the mock provider time out on 10% of calls.
- MCP hosts can run `python -m rushline.mcp_server` with a token from `python -m rushline.auth mcp-token <email>`.

## Tests and benchmarks

```bash
uv run pytest                                  # 176 tests, separate rushline_test database
uv run ruff check . && uv run ruff format --check .
uv run python bench/holds.py --trials 5        # locking strategies
uv run python bench/payments.py --timeout-rate 0.1
uv run python bench/plans.py                   # query plans on 500k seats
RUSHLINE_LIVE_EVALS=1 uv run pytest tests/test_evals.py -k openai -v   # real model (costs money)
```

**The tests use real Postgres, never SQLite,** because locking behaviour is the point. Race tests pause every racer at the worst moment, so they fail on any machine if a strategy is unsafe. The agent is tested end to end with scripted models, and with OpenAI when a key is set.

## Deploy

**Terraform for AWS** is in `infra/`: a VPC without a NAT gateway, ECS Fargate, RDS, ElastiCache, SQS with a DLQ, Secrets Manager, ECR and an ALB, plus SLO alarms and a budget alarm.

**Deploys** use GitHub Actions with OIDC, so no AWS keys are stored anywhere. The stack is validated in CI and was first applied by hand on 2026-11-30; the deploy found five problems the validation couldn't. See [docs/deploy.md](docs/deploy.md), including a cost estimate. Operations are covered by [SLOs](docs/slo.md), OpenTelemetry traces from the agent through the API to SQL, and one [postmortem](docs/postmortems/2026-11-26-agent-memory-leak.md).

## Layout

```
src/rushline/
  main.py, config.py, deps.py   app wiring, RUSHLINE_* settings, shared dependencies
  auth.py                       JWT with actor (user, agent, mcp), dev login, MCP tokens
  shows.py, cache.py            shows, seat map, cache with stampede protection
  holds.py, idempotency.py      holds, five claim strategies, Idempotency-Key
  bookings.py, payments.py      authorize then capture; timeouts mean "unknown"
  mockpay.py                    mock payment provider with fault injection
  worker.py, outbox.py, queue.py  background jobs, outbox, SQS or Redis job queue
  ratelimit.py                  per-user limits in Redis
  runs.py                       conversations, runs, approvals, live streams (SSE)
  policies.py, embeddings.py    venue policy search (pgvector + full text, citations)
  agent/                        LLM gateway, tools, LangGraph graph, plain loop, worker
  mcp_server.py                 MCP server over the API
  telemetry.py, observability.py  traces, request ids, JSON logs
  health.py, ops.py, seed.py    probes, one-off operations, demo data
  static/chat.html              the chat page
migrations/      hand-written SQL migrations
data/policies/   venue policies the agent searches
bench/           benchmarks (locking, payments, query plans, HTTP load)
infra/           Terraform and the deploy script
tests/           pytest against real Postgres and Redis
docs/            design, ADRs, benchmarks, SLOs, postmortem, deploy guide
```
