# Changelog

All notable changes to LaneBox are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-12

### Added

- **Zero-dependency bootstrap command**: `python3 -m lanebox init --project <name> --domain <domain>` generates a complete `lanebox.yaml` starter configuration with validation parity.
- **Dynamic control-plane routing API**: `GET /api/v1/routes` (token-authenticated), `GET /internal/routes` (internal loopback / CIDR trusted), `cli/lanectl.py routes`, and MCP tool `lane_routes` (**16 MCP tools total**).
- **Zero-Nacos live Spring Cloud routing**: [`adapters/spring-lane-starter`](adapters/spring-lane-starter/README.md) (`0.3.0`) polls `GET /api/v1/routes` via `LaneServiceRouter` (`control-plane-url`, `control-plane-token`, `sync-interval-ms`) alongside static `lanebox.routes` and includes a JUnit 5 integration/unit test suite (`LaneBoxStarterTests`).
- **Multi-node SSH artifact transfer & container runtime controls**:
  - Remote `ssh://<user>@<ip>` deploys now transfer built artifacts via `scp` into `/opt/lanebox/artifacts/<service>/<tag>` and clean up remote artifacts on teardown.
  - Per-backend `container_port`, `docker_image`, `network_mode` (`bridge` | `host`), and `env` configuration.
- **Custom shell build plugin**: `CustomShellBuildRunner` (`builder: custom_shell`) for arbitrary build scripts and custom binaries.
- **Git merge awareness & automatic reaping**:
  - `count_commits_behind` surfaces `behind_base_commits` during `plan` and `status` checks.
  - `cluster.auto_teardown_merged` enables `LaneMonitor` to detect merged commits into `base_branch`, automatically reclaim lanes, and emit `merged_auto_teardown` alerts.
- **Trace-correlated smoke verification**: `POST /api/v1/smoke` (`lanectl smoke --verify-service`, `lane_smoke`) injects `X-Lane` + `X-Trace-Id` and correlates container logs to verify the lane actually served the request.
- **Frontend static bundle Nginx fallback**: `runtime/nginx/render_nginx.py --frontends-root` serves deployed frontend lane bundles with `error_page 404 = @upstream_fallback`.
- **Operations & documentation**: added [`deploy/lanebox.service`](deploy/lanebox.service), [`docs/PRODUCTION.md`](docs/PRODUCTION.md), and `CHANGELOG.md`.

### Changed

- Upgraded `mcp/server.py` `serverInfo.version` to mirror `lanebox.__version__` (`0.3.0`).
- Restricted internal route trust via configurable `security.trusted_internal_cidrs` while continuing to reject proxied requests with `X-Forwarded-For` / `X-Real-IP`.
- Updated `examples/spring-cloud-demo` (`0.3.0`) and `Dockerfile.java` to build cleanly with packaged shaded/boot JARs.

## [0.2.0] - 2026-12-12

### Added

- **MCP Stdio server** (`mcp/server.py`) with 15 tools for AI agents.
- **Agent CLI** (`cli/lanectl.py`) with `--json`, structured exit codes (`0`/`2`/`3`/`4`/`5`), `plan`, `deploy`, `teardown`, `mq-replay`, `job-list`, `job-trigger`, `job-log`, `job-kill`, `smoke`, and `nodes`.
- **Middleware interceptors & triggers**: Config proxy (`/internal/config-proxy/`), Kafka/RabbitMQ/RocketMQ-style replay proxy, and XXL-JOB pure-stdlib JVM `.class` bytecode scanner + direct executor trigger/log/kill.
- **Edge Nginx & Local TLS**: `runtime/nginx/render_nginx.py` and `runtime/nginx/tls-ca.sh`, plus multi-node bootstrap/routing scripts.
- **End-to-end runnable Spring Cloud demo**: `examples/spring-cloud-demo` (`demo-gateway`, `demo-user-service`, `demo-order-service`).
- **Dark-mode Web Console & Floating Swimlane Overlay**: Raycast-inspired dark/light UI theme and zero-intrusion browser overlay bar.

## [0.1.0] - 2026-12-12

### Added

- Initial clean-room LaneBox architecture, core SQLite state store, zero-dependency control-plane HTTP API, authentication, Web UI skeleton, and hygiene CI guardrails.
