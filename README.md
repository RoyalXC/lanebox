# LaneBox

[中文文档](./README_zh-CN.md)

**Lightweight side-car microservice test swimlanes & AI-native dev-test workbench.**

LaneBox lets engineering teams spin up isolated feature lanes beside a shared `test` environment without touching shared Kubernetes clusters or CI pipelines: **deploy only the 1–2 services you changed on a low-cost Docker VM, and let every untouched service fall back seamlessly to the shared baseline.**

## Why LaneBox?

| Challenge | Heavy Service Mesh (Istio / MSE) | Laptop Tunnels (Telepresence / Mirrord) | LaneBox |
| :--- | :--- | :--- | :--- |
| **Cluster Footprint** | Invades shared K8s control plane | Needs K8s API access per developer | Zero K8s intrusion (Docker side-car host) |
| **Shareable Test URLs** | Complex VirtualService setups | Breaks when laptop sleeps or disconnects | Always-on `<tag>.lane.example.test` with TTL & sleep/wake |
| **Memory Efficiency** | Heavy sidecars/agents | Local laptop RAM | Per-service `-Xmx` budgets + `sleep` (stop, keep artifacts) / `wake` |
| **Developer Workbench** | Routing only | Local IDE only | In-page Shadow DOM overlay (routing matrix, logs, job trigger, MQ replay) |
| **AI Coding Agent Ready** | None | CLI tunnel only | Built-in `plan` (Git/SQL diff) -> `smoke` (Trace verification) -> `sleep` loop |

## Architecture

```mermaid
flowchart LR
    Client["Developer / QA / AI Coding Agent"] --> Edge["Edge Proxy & TLS (*.lane.example.test)"]
    Edge -->|"Injects X-Lane-Tag & Overlay"| SvcA["order-service (lane: feat-x)"]
    Edge -->|"Fallback to Baseline"| BaseB["auth-service (shared baseline)"]
    Control["LaneBox Control Plane (Python stdlib core)"] -->|"Schedule / Sleep / Wake"| SvcA
    Control -->|"Smoke & Log Trace"| Edge
    Control -->|"Webhook Cards"| Notify["Feishu / Slack / Webhook"]
```

## Quickstart (Current M1 Foundation)

LaneBox's control plane and CLI require **Python 3.11+ with zero third-party runtime dependencies**.

```bash
# 1. Validate configuration
python3 -m lanebox validate --config lanebox.example.yaml

# 2. Start the control plane locally
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. Inspect via CLI or browser
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py status
python3 cli/lanectl.py plan --repo .
```

Open `http://127.0.0.1:18099` for the Raycast-inspired dark/light dashboard (`lanebox_color_scheme_v1`).

## 3-Minute Spring Boot Demo & MCP Server

- **Spring Boot 3 Demo**: Run `cd examples/spring-cloud-demo && docker compose up --build -d` (see [Demo Guide](./examples/spring-cloud-demo/README.md)) to observe `demo-order-service` hitting lane `feat-order`, `demo-user-service` falling back to baseline via [spring-lane-starter](./adapters/spring-lane-starter/README.md), and direct `@XxlJob` triggering.
- **Zero-Dependency MCP Server**: Add to Claude Code / Cursor / Codex / Antigravity:
  ```json
  {
    "mcpServers": {
      "lanebox": {
        "command": "python3",
        "args": ["-m", "mcp.server"],
        "env": { "LANEBOX_URL": "http://127.0.0.1:18099", "LANEBOX_TOKEN": "<token>" }
      }
    }
  }
  ```

## Status & Roadmap

LaneBox targets **Docker hosts + Java (Maven / Spring Cloud / Nacos / XXL-JOB) + Node frontends** as first-class citizens:

- **M0–M1 (Done)**: Clean-room repository, `lanebox.yaml` schema, zero-dep HTTP/SQLite control plane, 6 plug-in contracts, local RBAC tokens, TTL renewal, SSRF-safe `smoke` probe, Git SQL/migration inspection, webhook notifier, Raycast dark/light dashboard, `lanectl` CLI.
- **M2 (Done)**: Pluggable Maven/pnpm builders, Docker/SSH node runtime driver & scheduler (`sleep`/`wake`, log filtering & summary), async deploy pipeline, Spring Config Proxy & Nacos adapters, XXL-JOB bytecode scanner + loopback callback proxy + live overlay workbench, and optional RocketMQ workbench descriptor.
- **M3 (Done)**: `adapters/spring-lane-starter/`, `examples/spring-cloud-demo/` Docker Compose sandbox, zero-dep JSON-RPC Stdio `LaneBox MCP Server`, and `skills/lanebox-dev-loop/`.
- **M4 (`v0.1.0` Next)**: Demo recording/GIF, container image publishing, and `v0.2+` plugins (Go/Python builders, Kafka replay, K8s runtime driver).

## License

[Apache License 2.0](./LICENSE)
