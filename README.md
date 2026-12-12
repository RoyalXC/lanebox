# LaneBox

[中文文档](./README_zh-CN.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/github/v/release/RoyalXC/lanebox)](https://github.com/RoyalXC/lanebox/releases)
[![Python 3.11+ Zero-Deps](https://img.shields.io/badge/Python-3.11%2B%20Stdlib%20Only-3776ab.svg)](./pyproject.toml)
[![Spring Boot 3 Starter](https://img.shields.io/badge/Spring%20Boot-3.x%20Starter-6db33f.svg)](./adapters/spring-lane-starter/README.md)
[![CI](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml/badge.svg)](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml)

**Lightweight side-car microservice test swimlanes & AI-native dev-test workbench.**

LaneBox lets engineering teams spin up isolated feature lanes beside a shared `test` environment without touching shared Kubernetes clusters or CI pipelines: **deploy only the 1–2 services you changed on a low-cost Docker VM, and let every untouched service fall back seamlessly to the shared baseline.**

## Workbench Preview

**Interactive Demo Walkthrough** (Baseline vs Feature Lane -> Shadow DOM Overlay Routing Matrix, Quick Logs & Direct `@XxlJob` Trigger -> Raycast Dark Control Plane & Live Smoke Probe):

![LaneBox Live Interactive Demo](./docs/assets/lanebox-demo.gif)

**Raycast-inspired Dark/Light Control Plane** (`+ Deploy`, `Tokens`, `sleep`/`wake`/`teardown`, container logs + error summary, ingress smoke probe, live node memory, and direct `@XxlJob` trigger):

![LaneBox Control Plane Dashboard (Raycast Dark)](./docs/assets/dashboard-dark.png)

**Zero-CSS-conflict Shadow DOM In-Page Overlay** (injected automatically on `<tag>.<base_domain>` pages for Routing Matrix, Quick Logs, and live `@XxlJob` triggering):

![In-Page Shadow DOM Overlay - Routing Matrix](./docs/assets/demo-overlay-matrix.png)

![In-Page Shadow DOM Overlay - Live XXL-JOB Trigger](./docs/assets/demo-overlay-xxl.png)

## Why LaneBox?

| Challenge | Shared `test` Env | Heavy Service Mesh (Istio / MSE) | Laptop Tunnels (Telepresence / Mirrord) | LaneBox |
| :--- | :--- | :--- | :--- | :--- |
| **Isolation & Shareable URLs** | Branches overwrite each other constantly | Isolated via complex `VirtualService` rules | Breaks when developer laptop sleeps | Always-on `<tag>.lane.example.test` with TTL & baseline fallback |
| **Setup & Dependencies** | Shared CI/CD & K8s pipeline bottlenecks | Invades shared K8s control plane | Requires per-developer K8s API access | Single Docker VM + **Python 3.11+ stdlib only (zero pip deps)** |
| **Memory Efficiency** | Fixed baseline footprint | Heavy sidecars & control-plane agents | Consumes local laptop RAM | Per-service `-Xmx` budgets, Fast-Patch & `sleep` / `wake` |
| **Developer Workbench** | None (manual K8s logs/port-forward) | Routing rules only | Local IDE debugging only | In-page Shadow DOM overlay (routing matrix, logs, `@XxlJob`, MQ) |
| **AI Coding Agent Ready** | Shared state breaks concurrent agents | No native agent loop | CLI tunnel only | Built-in **18-tool Stdio MCP** + `--json` CLI (`plan -> smoke -> sleep`) |
| **Legacy Migration** | Risky all-or-nothing rewrites | High migration cost | Dev-only workaround | **Strangler-Fig** `http_overrides` / `startup_hooks` / `deploy_executor` |

## Architecture

```mermaid
flowchart LR
    Client["Developer / QA / AI Coding Agent"] --> Edge["Edge Nginx & TLS (*.lane.example.test)"]
    Edge -->|"Injects X-Lane-Tag & Overlay"| SvcA["order-service (lane: feat-x)"]
    Edge -->|"Fallback to Baseline"| BaseB["auth-service (shared baseline)"]
    Control["LaneBox Control Plane (Python stdlib core)"] -->|"Schedule / Sleep / Wake"| SvcA
    Control -->|"Smoke & Log Trace"| Edge
    Control -->|"Direct Beat / Run / Log"| SvcA
    Control -->|"Webhook Cards"| Notify["Feishu / Slack / Webhook"]
```

## Quickstart

### Option A: 3-Minute Spring Boot 3 Demo (Recommended)

Run the self-contained Spring Boot 3 sandbox (`demo-gateway` + `demo-order-service` in lane `feat-order` + `demo-user-service` falling back to `baseline`):

```bash
cd examples/spring-cloud-demo
docker compose up --build -d
```

- **Dashboard**: `http://127.0.0.1:18099/?token=demo-admin-token`
- **Feature Lane**: `http://feat-order.localhost:8088` (hits `demo-order-service (feat-order)` -> falls back to `demo-user-service (baseline)`)
- **Baseline**: `http://baseline.localhost:8088`
- **Floating Workbench**: click the bottom-right `LANE: feat-order` pill to inspect Routing Matrix, tail logs, or trigger `@XxlJob("orderSyncDemoJob")` directly. See [Demo Guide](./examples/spring-cloud-demo/README.md).

### Option B: Docker Control Plane

```bash
docker build -t lanebox:local .
# Or pull published release image: docker pull ghcr.io/royalxc/lanebox:v0.6.0

docker run -d --name lanebox-control \
  -p 18099:18099 \
  -e LANEBOX_ADMIN_TOKEN="dev-admin-token" \
  -v lanebox-data:/var/lib/lanebox \
  ghcr.io/royalxc/lanebox:v0.6.0
```

### Option C: Zero-Dependency Local Python & `lanectl` CLI

LaneBox's control plane and CLI require **Python 3.11+ with zero third-party runtime dependencies**:

```bash
# 1. Bootstrap & validate declarative configuration
python3 -m lanebox init --project my-app --domain lane.example.test --out lanebox.yaml
python3 -m lanebox validate --config lanebox.yaml

# 2. Start the control plane locally (with background health/TTL/merge-reap monitor)
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. Inspect nodes, routes, plan, deploy, run trace-verified smoke tests, trigger @XxlJob, or tear down via CLI
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py nodes --json
python3 cli/lanectl.py routes --json
python3 cli/lanectl.py plugins --json
python3 cli/lanectl.py plan --repo . --json
python3 cli/lanectl.py deploy --service order-service --branch feat/order-discount --wait --json
python3 cli/lanectl.py job-log --job-id <job_id> --json
python3 cli/lanectl.py smoke --tag feat-order-discount --path /api/orders/1001 --verify-service order-service --json
python3 cli/lanectl.py xxl-trigger --service order-service --tag feat-order-discount --handler orderSyncDemoJob --wait --json
python3 cli/lanectl.py tokens --action issue --operator alice --label ci
python3 cli/lanectl.py teardown --tag feat-order-discount
```

### Option D: Zero-Dependency Stdio MCP Server (Claude Code / Cursor / Codex / Antigravity)

Configure your coding agent directly with Python stdlib (`mcp/server.py`, **18 tools** including `lane_deploy`, `lane_job_log`, `lane_teardown`, `lane_nodes`, `lane_routes`, `lane_plugins`, `lane_smoke`, `lane_logs_summary`, `lane_xxl_trigger`, `lane_sleep`, `lane_wake`, `lane_renew`) and [skills/lanebox-dev-loop/SKILL.md](./skills/lanebox-dev-loop/SKILL.md):

```json
{
  "mcpServers": {
    "lanebox": {
      "command": "python3",
      "args": ["-m", "mcp.server"],
      "env": {
        "LANEBOX_URL": "http://127.0.0.1:18099",
        "LANEBOX_TOKEN": "<token>"
      }
    }
  }
}
```

### Option E: Edge Proxy, Enterprise Plugin Pack & Production Operations

- Generate local dev Root CA + wildcard certs and render Edge Nginx with `X-Lane-Tag`, overlay injection, optional frontend static fallback (`--frontends-root`), and custom script/include hooks (`--extra-head-script`, `--extra-include`):
  ```bash
  ./runtime/nginx/tls-ca.sh --domain lane.example.test --out-dir ./tls
  python3 runtime/nginx/render_nginx.py --config lanebox.example.yaml --tls --frontends-root ./frontends --out ./nginx.conf
  ```
- Extend LaneBox cleanly without forking core via `plugins.modules`, `ForwardAuthProvider` (`forward_auth` / `hybrid`), ABI-guarded Java `maven_fast_patch`, `GitLabMergeDetector` / `GitHubMergeDetector`, persistent job logs & SSE streams, `artifact_gc`, Nacos soak checks, and RocketMQ HTTP/CLI bridge: see [`docs/PLUGINS.md`](./docs/PLUGINS.md).
- Built-in `LaneMonitor` background daemon syncs container status (exit/OOM alerts), warns on expiring TTLs, reaps expired and merged lanes (with `merged_grace_minutes`), runs artifact disk GC, and emits cooldown-deduplicated low-memory alerts.
- Production systemd unit & multi-node deployment manual: see [`deploy/lanebox.service`](./deploy/lanebox.service) and [`docs/PRODUCTION.md`](./docs/PRODUCTION.md).

## Roadmap & Changelog

- **M0–M4 (`v0.1.0` Done)**: Clean-room foundation, declarative config, Raycast dashboard, 3-tab Shadow DOM overlay, Spring Boot 3 starter & 3-minute demo, Edge Nginx/TLS generators, container image, and automated GHCR releases.
- **M5 (`v0.2.0` Done)**: Full end-to-end `DeployWorker`, teardown, live local/SSH host RAM probing, `LaneMonitor` daemon, `/internal/config-proxy/` + XXL `accessToken` caching + PID port discovery, Dashboard UI, and MCP + `lanectl` parity.
- **M6 (`v0.3.0` Done)**: Multi-node SSH `scp` artifact sync, `network_mode: bridge|host`, `builder: custom_shell`, `lanebox init`, `auto_teardown_merged`, trace-correlated `smoke --verify-service`, zero-Nacos dynamic Spring routing (`LaneServiceRouter` + JUnit 5 tests), Edge Nginx `--frontends-root`, systemd unit, and production guide.
- **M7 (`v0.4.0` Done)**: Enterprise Pluggable Architecture (`PluginRegistry` + `plugins.modules` + `/api/v1/ext/<plugin>/*`), `ForwardAuthProvider`, ABI-guarded Java `maven_fast_patch`, persistent job logs + SSE streams, disk quota `artifact_gc`, `GitLabMergeDetector` / `GitHubMergeDetector` + `merged_grace_minutes`, `--dns`/`--add-host`/volume & `ContainerHook`, Nacos soak checks, RocketMQ bridge, Nginx extension injection, **18 MCP tools**, and [`docs/PLUGINS.md`](./docs/PLUGINS.md).
- **`v0.4.1` (Done)**: Strangler-Fig enterprise migration hooks (`http_overrides`, `http_fallbacks`, `startup_hooks`, `deploy_executor` on `PluginRegistry`), configurable `cluster.container_prefix` matching existing platform containers, and dedicated `/lanebox` UI co-existence route.
- **`v0.5.0` (Done)**: Generic per-`(service, tag)` Spring Cloud Config overrides (`GET/POST/DELETE /api/v1/config/*`, `lanectl config`, **20 MCP tools** including `lane_config_get`/`lane_config_set`), `/internal/config-proxy-svc/` support, multi-module unpacked `BOOT-INF/lib/*.jar` `@XxlJob` scanner + cold-start config-center token lookup, `POST /api/v1/services/<svc>/<tag>/restart`, Dashboard Config/Restart/MQ Replay/Frontend panels, and `plugins.extra_dashboard_scripts`.
- **`v0.6.0` (Done)**: Raycast pure-black/light Dashboard UI overhaul (sticky translucent header, overview telemetry cards with meters, live SSE container & build log viewers, job retry, server-side paginated Jobs/Audit tables, Routing Matrix inspector, viewport-aware row action popovers, non-blocking toasts, `/favicon.svg`, Spring Config upstream baseline inspection with secret masking, and one-click `/actuator/refresh`), enriched local & SSH node host telemetry, and lifted jobs/audit query caps. See [`CHANGELOG.md`](./CHANGELOG.md).
- **Future**: Native Go / Python / Node.js framework adapters, Kafka message bridge, and Kubernetes Deployment runtime driver.

## Contributing

Contributions are welcome! LaneBox keeps its core within the **Python 3.11+ standard library** with zero runtime dependencies and uses clean plugin slots for ecosystem adapters.

- Read the developer workflow & PR checklist in [`CONTRIBUTING.md`](./CONTRIBUTING.md) and [`docs/PLUGINS.md`](./docs/PLUGINS.md).
- Browse starter-friendly tasks labeled [`good first issue`](https://github.com/RoyalXC/lanebox/labels/good%20first%20issue).

## License

[Apache License 2.0](./LICENSE)
