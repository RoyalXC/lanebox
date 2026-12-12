# LaneBox

[中文文档](./README_zh-CN.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](./LICENSE)
[![Python 3.11+ Zero-Deps](https://img.shields.io/badge/Python-3.11%2B%20Stdlib%20Only-3776ab.svg)](./pyproject.toml)
[![Spring Boot 3 Starter](https://img.shields.io/badge/Spring%20Boot-3.x%20Starter-6db33f.svg)](./adapters/spring-lane-starter/README.md)
[![CI](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml/badge.svg)](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml)

**Lightweight side-car microservice test swimlanes & AI-native dev-test workbench.**

LaneBox lets engineering teams spin up isolated feature lanes beside a shared `test` environment without touching shared Kubernetes clusters or CI pipelines: **deploy only the 1–2 services you changed on a low-cost Docker VM, and let every untouched service fall back seamlessly to the shared baseline.**

## Workbench Preview

**Raycast-inspired Dark/Light Control Plane** (`sleep`/`wake`, container logs + error summary, ingress smoke probe, and direct `@XxlJob` trigger):

![LaneBox Control Plane Dashboard (Raycast Dark)](./docs/assets/dashboard-dark.png)

**Zero-CSS-conflict Shadow DOM In-Page Overlay** (injected automatically on `<tag>.<base_domain>` pages for Routing Matrix, Quick Logs, and live `@XxlJob` triggering):

![In-Page Shadow DOM Overlay - Routing Matrix](./docs/assets/demo-overlay-matrix.png)

![In-Page Shadow DOM Overlay - Live XXL-JOB Trigger](./docs/assets/demo-overlay-xxl.png)

## Why LaneBox?

| Challenge | Heavy Service Mesh (Istio / MSE) | Laptop Tunnels (Telepresence / Mirrord) | LaneBox |
| :--- | :--- | :--- | :--- |
| **Cluster Footprint** | Invades shared K8s control plane | Needs K8s API access per developer | Zero K8s intrusion (Docker side-car host) |
| **Shareable Test URLs** | Complex VirtualService setups | Breaks when laptop sleeps or disconnects | Always-on `<tag>.lane.example.test` with TTL & sleep/wake |
| **Memory Efficiency** | Heavy sidecars/agents | Local laptop RAM | Per-service `-Xmx` budgets + `sleep` (stop, keep artifacts) / `wake` |
| **Developer Workbench** | Routing only | Local IDE only | In-page Shadow DOM overlay (routing matrix, logs, job trigger, MQ replay) |
| **AI Coding Agent Ready** | None | CLI tunnel only | Native Stdio MCP server + `plan` (Git/SQL) -> `smoke` -> `xxl` -> `sleep` loop |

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
# Or pull published release image: docker pull ghcr.io/royalxc/lanebox:v0.1.0

docker run -d --name lanebox-control \
  -p 18099:18099 \
  -e LANEBOX_ADMIN_TOKEN="dev-admin-token" \
  -v lanebox-data:/var/lib/lanebox \
  ghcr.io/royalxc/lanebox:v0.1.0
```

### Option C: Zero-Dependency Local Python & `lanectl` CLI

LaneBox's control plane and CLI require **Python 3.11+ with zero third-party runtime dependencies**:

```bash
# 1. Validate declarative configuration
python3 -m lanebox validate --config lanebox.example.yaml

# 2. Start the control plane locally
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. Inspect lanes, run SSRF-safe smoke tests, logs, sleep/wake, or @XxlJob jobs via CLI
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py status --json
python3 cli/lanectl.py plan --repo . --json
python3 cli/lanectl.py smoke --tag feat-order --path /api/orders/1001 --json
python3 cli/lanectl.py xxl-trigger --service order-service --tag feat-order --handler orderSyncDemoJob --wait --json
```

### Option D: Zero-Dependency Stdio MCP Server (Claude Code / Cursor / Codex / Antigravity)

Configure your coding agent directly with Python stdlib (`mcp/server.py`, 12 tools) and [skills/lanebox-dev-loop/SKILL.md](./skills/lanebox-dev-loop/SKILL.md):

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

### Option E: Generate Edge Nginx & Local Wildcard TLS Configs

```bash
# Generate local dev Root CA + wildcard cert for *.lane.example.test
./runtime/nginx/tls-ca.sh --domain lane.example.test --out-dir ./tls

# Render Nginx reverse-proxy & overlay injection config from lanebox.yaml
python3 runtime/nginx/render_nginx.py --config lanebox.example.yaml --tls --out ./nginx.conf
```

## Roadmap

- **M0–M1 (`v0.1.0` Done)**: Clean-room repository, CI secret/hygiene guard, `lanebox.yaml` schema, zero-dep HTTP/SQLite control plane, 6 plug-in contracts, local RBAC tokens, TTL renewal, SSRF-safe `smoke` probe, Git SQL/migration inspection, webhook notifier, Raycast dark/light dashboard, `lanectl` CLI.
- **M2 (`v0.1.0` Done)**: Pluggable Maven/pnpm builders, Docker/SSH node runtime driver & scheduler (`sleep`/`wake`, log filtering & error summary), async deploy pipeline, Spring Config Proxy & Nacos adapters, XXL-JOB bytecode scanner + loopback callback proxy + live 3-tab overlay workbench, and optional RocketMQ workbench descriptor.
- **M3 (`v0.1.0` Done)**: `adapters/spring-lane-starter/`, `examples/spring-cloud-demo/` 3-minute Spring Boot 3 sandbox, zero-dep JSON-RPC Stdio `LaneBox MCP Server`, and `skills/lanebox-dev-loop/`.
- **M4 (`v0.1.0` Done)**: Turnkey demo seed & live browser QA, root `Dockerfile`, Edge Nginx & TLS CA generators, interactive dashboard modals, screenshots, and automated GHCR + GitHub Release packaging.
- **v0.2+ (Next)**: Pluggable Go/Python builders, Kafka message replay workbench, and K8s Deployment runtime driver.

## License

[Apache License 2.0](./LICENSE)
