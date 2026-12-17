# LaneBox Enterprise Extension & Plugin Guide

LaneBox keeps its core 100% vendor-neutral while letting internal platform teams layer corporate SSO, GitLab/GitHub MR policies, custom builders, container flags, and Edge Nginx customizations in a clean-room external Python package (`Core + Extension Pack`).

## 1. Registering an Extension Pack (`plugins.modules`)

Configure dotted Python module names in `lanebox.yaml`:

```yaml
plugins:
  modules:
    - "my_enterprise_pack"
  extra_head_scripts:
    - "/__lanebox_ext/auth-bridge.js"
  extra_body_scripts:
    - "/__lanebox_ext/custom-panel.js"
  extra_dashboard_scripts:
    - "/__lanebox_ext/sso-bridge.js"
  extra_nginx_includes:
    - "/etc/lanebox/nginx-custom/*.conf"
```

When LaneBox starts, [`load_plugin_modules`](../lanebox/plugins/registry.py) imports each module and calls:

```python
def register_lanebox_plugin(registry, cfg):
    ...
```

## 2. Supported Extension Slots (`PluginRegistry`)

Defined in [`lanebox/plugins/base.py`](../lanebox/plugins/base.py) and [`lanebox/plugins/registry.py`](../lanebox/plugins/registry.py):

| Hook | Method on `registry` | Purpose |
| :--- | :--- | :--- |
| **`AuthProvider`** | `register_auth_provider(prov)` | Authenticate corporate SSO headers/cookies or JWTs before `LocalTokenAuthProvider` |
| **`BuildRunner`** | `register_builder(name, runner_or_factory)` | Register custom service builders selectable via `services.backend.<svc>.builder` |
| **`ContainerHook`** | `register_container_hook(hook)` | Mutate `docker run` CLI flags (`cmd`) or `env_vars` in `before_run(...)` |
| **`MergeDetector`** | `register_merge_detector(detector)` | Detect merged branches via custom VCS APIs with optional `merged_at` timestamp |
| **`WorkbenchPlugin`** | `register_workbench_plugin(plugin)` | Advertise custom developer tools in `GET /api/v1/plugins` and `lanectl plugins` |
| **Extension Routes** | `register_ext_route(plugin_id, handler)` | Mount authenticated `GET/POST/DELETE /api/v1/ext/<plugin_id>/<subpath>` endpoints |
| **HTTP Override / Fallback** | `register_http_override` / `register_http_fallback` | Strangler-Fig hooks to intercept or fall back legacy HTTP routes while keeping `/lanebox` and `/api/v1/*` intact |
| **Startup Hook** | `register_startup_hook(fn)` | Initialize plugin caches or background pollers cleanly on `lanebox serve` |
| **Deploy Executor** | `register_deploy_executor(fn)` | Delegate `DeployWorker.execute` to containerized build tools or external runners |

## 3. Built-In Enterprise Features (`v0.4.0`)

### Forward-Auth (`ForwardAuthProvider` / `CompositeAuthProvider`)

Place LaneBox behind Nginx `auth_request`, oauth2-proxy, Pomerium, or an internal SSO gateway:

```yaml
security:
  auth_mode: hybrid # local_token | forward_auth | hybrid
  trusted_internal_cidrs: ["127.0.0.1/32", "10.10.0.0/16"]
  forward_auth_user_header: X-Forwarded-User
  forward_auth_role_header: X-Forwarded-Role
  forward_auth_admin_users: ["platform-lead"]
```

- Forwarded headers are ONLY trusted when the direct socket peer belongs to loopback or `security.trusted_internal_cidrs`.
- In `hybrid` mode, `ForwardAuthProvider` evaluates first, followed by custom `AuthProvider` plugins, and falls back to `LocalTokenAuthProvider` (`Bearer` / `X-LaneBox-Token`) for CLI and MCP tools.

### ABI-Guarded Java Fast-Patch (`maven_fast_patch`)

Set `builder: maven_fast_patch` (or keep `maven_jar` with `fast_patch: true`) per Spring Boot service:

```yaml
services:
  backend:
    order-service:
      repo_url: https://github.com/example-org/order-service.git
      builder: maven_fast_patch
      build_args: "-pl order-app -am"
```

1. On a branch's first build (`base_jar` absent) or `force_clean=true`, LaneBox runs a full Maven package.
2. On subsequent pushes, [`analyze_fast_patch_eligibility`](../lanebox/plugins/builders/fast_patch.py) checks changed files:
   - Pure doc/metadata changes trigger safe fallback if no code changed.
   - Changes to `pom.xml`, `*.sql`, `application*.yml`, shared modules (`*-api`, `*-client`, `*-common`), or entity/DTO/VO/event packages automatically fall back to a full Maven build.
   - Safe implementation/controller edits run incremental `mvn compile` and atomically overlay `BOOT-INF/classes/` via `patch_spring_boot_jar`, preserving `BOOT-INF/lib/` `ZIP_STORED` alignment.

### Merge Grace Windows & GitLab/GitHub/SSH Detectors

```yaml
cluster:
  auto_teardown_merged: true
  merged_grace_minutes: 30
  artifact_max_per_service: 6
  artifact_max_total_mb: 3072
  dns_servers: ["127.0.0.1"]
  extra_hosts: ["shared-mq.internal:10.0.0.12"]
  nacos_verify_soak_sec: 2.0

adapters:
  vcs:
    type: git_ssh
    target_branch: master
    dry_run: true
    repositories:
      order-service: ssh://git@gitlab.example.test/group/order-service.git
```

- `git_ssh` fetches `target_branch` from the configured `repositories.<service>` SSH URL with `--filter=blob:none` and checks only the complete commit graph to see whether persisted full `deployed_commit_sha` is an ancestor. Servers without blob filtering support fail closed before the fetch; blobless partial worktrees are supported. It does not use the source branch ref or the worktree's `origin` URL.
- `dry_run: true` logs confirmed candidates and suppresses teardown. Enable `cluster.auto_teardown_merged` while dry-running so checks execute; remove `dry_run` only when ready to reclaim lanes. SSH detections always receive a persisted, deployment-scoped 30-minute grace period (or longer when configured), then recheck that the lane still has the same deployed SHA before teardown.
- Backend `deployed_commit_sha` is recorded from verified full worktree `HEAD`; the existing short `commit` field remains unchanged for API consumers. Existing GitLab/GitHub adapters still use their merged timestamp and `merged_grace_minutes` behavior.
- Frontend lanes can use the same trusted SSH detector by explicitly adding each frontend service name and its SSH URL under `adapters.vcs.repositories` (for example, `web-console: ssh://git@host/team/web-console.git`). Frontend deployments persist the full built `deployed_commit_sha`; each service/tag/deployment gets its own 30-minute-or-longer grace period. Reaping removes only that frontend registration and its unshared static output, protects `baseline`, and defers while a matching frontend deploy is queued or running.
- `LaneMonitor` (and `POST /api/v1/gc` / `lanectl gc`) invokes [`prune_artifacts`](../lanebox/core/artifact_gc.py) while protecting every active lane's `artifact_path`.

### Persistent Job Logs, SSE Streaming & RocketMQ Bridge

- Job logs persist in `<data-dir>/job-logs/<job_id>.log` (`GET /api/v1/jobs/<id>/log`, `lanectl job-log`, MCP `lane_job_log`).
- Server-Sent Events stream build/container output incrementally:
  - `GET /api/v1/jobs/<job_id>/stream`
  - `GET /api/v1/logs/<service>/<tag>/stream`
- Configure `adapters.rocketmq.replay_api_url` or `adapters.rocketmq.tool_command` to enable `GET /api/v1/mq/topics`, `POST /api/v1/mq/query`, and `POST /api/v1/mq/replay`.

### Configurable Container Prefix, Dedicated `/lanebox` UI & Dashboard Script Injection (`v0.4.1` – `v0.5.0`)

- Set `cluster.container_prefix` (default `lanebox`, pattern `^[a-z0-9][a-z0-9-]{0,31}$`) so `DockerRuntimeDriver` and `NodeScheduler` count and manage containers matching existing platform prefixes cleanly.
- The LaneBox Web UI is always reachable at `/lanebox` (and `/` unless overridden via `register_http_override`).
- Configure `plugins.extra_dashboard_scripts` to inject plugin JS modules directly into the LaneBox Control Plane dashboard (`/` and `/lanebox`).
- Manage per-`(service, tag)` Spring Cloud Config overrides via `/api/v1/config/<service>/<tag>`, `lanectl config`, the Dashboard **Config** dialog, and MCP `lane_config_get` / `lane_config_set` (**20 MCP tools**), automatically injected at top priority by `/internal/config-proxy/` and `/internal/config-proxy-svc/`.

## 4. Minimal Enterprise Plugin Example

```python
# my_enterprise_pack.py
from lanebox.plugins.base import Identity


class CustomCookieAuth:
    def authenticate(self, headers, *, client_ip: str = ""):
        user = (headers.get("X-Corp-User") or "").strip()
        if not user or client_ip not in ("127.0.0.1", "::1"):
            return None
        return Identity(user_id=user, operator=user, role="member", auth_source="corp_cookie")


class CorpNetworkHook:
    name = "corp-labels"

    def before_run(self, *, service, tag, node, cmd, env_vars):
        cmd.extend(["--label", f"corp.lane={tag}"])
        env_vars["CORP_ENV"] = "shared-test"


def _ext_ping(method, subpath, qs, body, ident, ctx):
    return 200, {"ok": True, "operator": ident.operator, "method": method, "subpath": subpath}


def register_lanebox_plugin(registry, cfg):
    registry.register_auth_provider(CustomCookieAuth())
    registry.register_container_hook(CorpNetworkHook())
    registry.register_ext_route("corp", _ext_ping)
```
