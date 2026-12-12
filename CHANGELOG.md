# Changelog

All notable changes to LaneBox are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.6.0] - 2026-12-13

### Added

- **Raycast Pure-Black / Light Console & Workbench Overhaul (`lanebox/web/*`)**:
  - Upgraded CSS design tokens (`tokens.css`) and two-state `color-scheme` switcher (`theme.js` / `index.html`) supporting `light-dark(...)` plus `@supports` fallback, CSS-driven sun/moon icons, and crisp Raycast pure-black (`#000000`) dark theme.
  - Added sticky translucent topbar navigation, SVG app icon (`/favicon.svg` / `/favicon.ico`), 5-card environment overview (active lanes, cluster memory bar, disk & CPU load, 24h deployments, TTL), and lane Routing Matrix inspector (`#matrix-dialog`).
  - Added live SSE container log streaming (`#logs-dialog`), live build log viewer (`#job-dialog` + `/api/v1/jobs/<id>/stream`), server-side paginated & searchable **Deployment Jobs** and **Audit Trail** tables, one-click job retry, viewport-aware Popover row menus (`#row-action-popover`), Safari-compatible modal light-dismiss fallback, and non-blocking toast notifications (`#toast-region`).
  - Enhanced XXL-JOB modal with handler search filter and collapsible advanced scheduling parameters (`block_strategy`, `timeout`, `broadcast_index`, `broadcast_total`), and Config dialog with upstream baseline inspection & `/actuator/refresh`.
- **Paginated APIs, Job Retry, Baseline Inspection & Actuator Refresh (`lanebox/api/server.py`, `SQLiteStore`)**:
  - Added `SQLiteStore.query_jobs_paginated`, `SQLiteStore.query_audit_paginated`, and `SQLiteStore.count_jobs_since`; deduplicated config override methods and raised `list_jobs`/`list_audit` upper limits from `200` to `2000`/`1000`.
  - Added `POST /api/v1/jobs/<job_id>/retry`, `GET /api/v1/config/<service>/<tag>?include_baseline=1` (with secret masking via `flat_dict_to_yaml`), `POST /api/v1/config/<service>/<tag>/refresh`, and `override_counts` + `overview_summary` on `/api/v1/status`.
  - Enriched `NodeScheduler.probe_node` (local and SSH) with `mem_total_mb`, `disk_total_gb`, `disk_used_gb`, `disk_free_gb`, `cpu_cores`, and `load1`.

## [0.5.0] - 2026-12-13

### Added

- **Per-`(service, tag)` Spring Config Overrides (`SQLiteStore`, `/api/v1/config/*`, `lanectl config`, MCP `lane_config_get`/`lane_config_set`)**:
  - Added `config_overrides` SQLite table and CRUD methods on `SQLiteStore`.
  - Extended `SpringConfigProxyAdapter` with `flatten_config_dict` and `inject_overrides`; `/internal/config-proxy/` and `/internal/config-proxy-svc/` now transparently merge per-lane YAML / key-value overrides alongside tag-routing properties.
- **Unpacked Artifact `@XxlJob` Scanning & Cold-Start Executor Support**:
  - Updated `scan_artifact_xxl_handlers` to also scan `BOOT-INF/lib/*.jar` inside both unpacked directories and fat JARs, using a fast `b"XxlJob"` pre-filter and skipping standard framework library prefixes.
  - Added cold-start `accessToken` lookup from upstream config center (`config_proxy.upstream_url/<service>/<default_profile>`) with negative caching and `adapters.xxl_job.artifact_roots` template fallback.
- **Service Restart & Dashboard / Extension Parity**:
  - Added `DockerRuntimeDriver.restart_service` and `POST /api/v1/services/<service>/<tag>/restart`.
  - Upgraded the Web Dashboard (`index.html`, `app.js`) with per-service **Config Overrides**, **Restart**, **Frontend Lanes** table, and integrated **MQ Workbench** modal, plus auto-load for cookie/SSO sessions.
  - Added `plugins.extra_dashboard_scripts` in `lanebox.yaml` so custom UI overlays (SSO login bar, custom diagnostics) load automatically inside `/`, `/index.html`, and `/lanebox`.

### Changed

- Bumped LaneBox core, CLI, MCP server, and `spring-lane-starter` to `0.5.0` (20 MCP tools).

## [0.4.1] - 2026-12-13

### Added

- **Configurable container prefix (`cluster.container_prefix`)**: supports existing container naming schemes (default `lanebox`) in `DockerRuntimeDriver` and `NodeScheduler` without breaking live containers, plus legacy `node` / `node_id` field resolution.
- **Strangler-Fig enterprise migration hooks on `PluginRegistry`**:
  - `register_http_override(matcher, handler)` and `register_http_fallback(handler)` for mounting legacy control-plane routes inside the single-process LaneBox HTTP server;
  - `register_startup_hook(fn)` for plugin initialization during `lanebox serve`;
  - `register_deploy_executor(fn)` to delegate build/deploy execution to containerized or external pipeline runners;
  - Always serves the native LaneBox console at `/lanebox` (alongside `/`) so administrators keep access even when `/` is overridden by a legacy UI.

## [0.4.0] - 2026-12-13

### Added

- **Enterprise plugin & extension architecture**:
  - Added [`PluginRegistry`](lanebox/plugins/registry.py) and `plugins.modules` dynamic loader (`register_lanebox_plugin(registry, cfg)`).
  - Extended [`lanebox/plugins/base.py`](lanebox/plugins/base.py) with `MergeDetector`, `ContainerHook`, and `ExtRouteHandler` mounted under `GET/POST/DELETE /api/v1/ext/<plugin_id>/<subpath>`.
  - Enhanced `GET /api/v1/plugins` (`lanectl plugins`, MCP `lane_plugins`) to report loaded extension modules, custom builders, and workbench plugins.
- **Forward-Auth & hybrid authentication**: added [`ForwardAuthProvider`](lanebox/auth/forward_auth.py) and `CompositeAuthProvider` supporting `security.auth_mode: forward_auth | hybrid | local_token` with strict CIDR peer validation.
- **ABI-guarded Java incremental fast-patch builder**: added [`FastPatchBuildRunner`](lanebox/plugins/builders/fast_patch.py) (`builder: maven_fast_patch` or `fast_patch: true`), automatically guarding `pom.xml`, `*.sql`, config, shared contract modules, and DTO/Entity/Event packages while preserving `BOOT-INF/lib/` `ZIP_STORED` layout in fat JAR overlays.
- **Persistent job logs & SSE real-time streaming**:
  - `DeployWorker` writes persistent job logs (`<data-dir>/job-logs/<job_id>.log`), exposed via `GET /api/v1/jobs/<id>/log`, `lanectl job-log`, and MCP `lane_job_log` (**18 MCP tools total**).
  - Added `GET /api/v1/jobs/<id>/stream` and `GET /api/v1/logs/<service>/<tag>/stream` SSE endpoints.
- **Artifact disk quota GC & Nacos readiness soak**:
  - Added [`prune_artifacts`](lanebox/core/artifact_gc.py) (plus `POST /api/v1/gc`, `lanectl gc`, and monitor sweep GC) protecting active lane artifacts.
  - Added `NacosRegistryAdapter.wait_instance_ready` triggered when `cluster.nacos_verify_soak_sec > 0`.
- **VCS merge detectors & grace period**: added `GitLabMergeDetector`, `GitHubMergeDetector`, and `GitLocalMergeDetector` in [`lanebox/plugins/vcs`](lanebox/plugins/vcs/merge_detectors.py) plus `cluster.merged_grace_minutes` in `LaneMonitor`.
- **Container network/volume injection & RocketMQ HTTP/CLI bridge**: added `cluster.dns_servers`, `cluster.extra_hosts`, `services.backend.<svc>.volumes`, and `GET /api/v1/mq/topics`, `POST /api/v1/mq/query`, `POST /api/v1/mq/replay` in `RocketMqWorkbenchPlugin`.
- **Nginx extension injection**: `render_nginx.py` and `plugins:` config now support `extra_head_scripts`, `extra_body_scripts`, and `extra_nginx_includes`.
- **Documentation**: added [`docs/PLUGINS.md`](docs/PLUGINS.md).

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
