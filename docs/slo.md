# Service level objectives

What "working" means for Rushline, how it's measured, and what alerts. The alarms are defined in `infra/monitoring.tf`, and all of them email the address in `alert_email`.

## SLOs

| SLO | Target | Measured by | Alarm |
|---|---|---|---|
| **No double bookings** | 0, always | `UNIQUE (hold_id)` on bookings and the seat claim strategy (ADR 002). Race tests on every push | A correctness bug, not an alert: CI blocks it |
| **Availability** | 99.5% of API requests don't fail with 5xx, per 30 days | ALB `HTTPCode_Target_5XX_Count / RequestCount` | `rushline-5xx-rate`: over 1% for 5 minutes |
| **Hold and booking latency** | p99 < 1 s during a spike | ALB `TargetResponseTime` p99 | `rushline-p99-latency`: over 1 s for 10 minutes |
| **Seat map latency** | p99 < 200 ms | Load test (`docs/benchmarks/load-v3.md`): 22.7 ms at 600 rps of spike traffic | Covered by the p99 alarm. A per-route alarm needs app metrics |
| **No lost payments** | Every payment ends confirmed, released or flagged | Worker reconciliation and capture retries (ADR 003), plus the reliability check | `rushline-capture-failed`: any `capture failed` log line |
| **Agent runs finish** | Jobs don't fail repeatedly | SQS redelivery, then the DLQ after 5 receives | `rushline-agent-jobs-dlq`: any message in the DLQ |
| **Serving at all** | At least 1 healthy API task | ALB `HealthyHostCount` (readiness, `/ready`) | `rushline-no-healthy-api`: under 1 for 3 minutes |

## Error budget

99.5% over 30 days allows about 3.6 hours of failed requests a month.

- **Budget left:** ship as normal.
- **Budget spent:** stop feature work and fix reliability until the 30-day window recovers. Every page gets a short postmortem ([example](postmortems/2026-11-26-agent-memory-leak.md)).

## Why these alarms and not others

- **They're symptoms, not causes.** They fire on what users feel: errors, slowness, money stuck, jobs failing. RDS CPU or Redis memory can be read on a dashboard, but they don't page anyone.
- **`capture_failed` and the DLQ fire on the first event,** because each one needs a person: seats booked but money not captured, or a run that failed 5 times.
- **Seat map latency isn't alarmed separately,** because the ALB only reports latency for all routes together. A per-route alarm needs app-level metrics from the OpenTelemetry pipeline, once a collector is deployed.
