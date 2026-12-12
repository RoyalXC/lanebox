# LaneBox 3-Minute Spring Boot Demo

Demonstrates isolated swimlane routing (`demo-order-service` on lane `feat-order`) alongside shared baseline fallback (`demo-user-service` on `baseline`), plus direct `@XxlJob("orderSyncDemoJob")` execution, live container log inspection, and the in-page Shadow DOM overlay.

## Prerequisites

- Docker & Docker Compose (Java/Maven build happens inside `Dockerfile.java`).

## Start the Sandbox

```bash
cd examples/spring-cloud-demo
docker compose up --build -d
```

1. Open the LaneBox dashboard at `http://127.0.0.1:18099/?token=demo-admin-token` (or connect manually with token `demo-admin-token`).
2. Compare baseline vs lane routing in two browser tabs or via `curl`:
   - Baseline: `http://baseline.localhost:8088` -> calls `demo-order-service (baseline)` -> `demo-user-service (baseline)`.
   - Feature lane: `http://feat-order.localhost:8088` -> calls `demo-order-service (feat-order)` -> `demo-user-service (baseline fallback)`.
3. Click the floating **LANE: feat-order** pill in the bottom-right corner to inspect Routing Matrix, Quick Logs, and trigger `@XxlJob("orderSyncDemoJob")` live.
4. Tear down when finished:

```bash
docker compose down -v
```
