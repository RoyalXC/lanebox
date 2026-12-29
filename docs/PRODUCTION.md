# LaneBox Production & Multi-Node Operations Guide

This guide covers deploying LaneBox on a single shared test host or across a multi-node SSH Docker pool, wiring Edge Nginx + local TLS, and connecting Spring Cloud services without requiring Nacos or K8s.

## 1. Quick Bootstrap

Generate a starter configuration with zero external dependencies:

```bash
python3 -m lanebox init --project my-app --domain lane.example.test --out /etc/lanebox/lanebox.yaml
python3 -m lanebox validate --config /etc/lanebox/lanebox.yaml
```

Edit `/etc/lanebox/lanebox.yaml` to set:

- `security.auth_mode: local_token | forward_auth | hybrid` and `security.admin_token_env` (defaults to `LANEBOX_ADMIN_TOKEN`)
- `security.trusted_internal_cidrs` if reverse proxies or internal workers call Forward-Auth or `/internal/*` endpoints
- `plugins.modules` for external corporate SSO / VCS / custom builder packs (see [`docs/PLUGINS.md`](./PLUGINS.md))
- `services.backend` / `services.frontend` and `cluster.nodes`

## 2. Deployment Modes

### Host-Native Control Plane (`systemd`)

Recommended when managing containers across the local Docker daemon and SSH worker hosts:

1. Create a dedicated user and state directory:

   ```bash
   sudo useradd --system --create-home --home-dir /opt/lanebox lanebox
   sudo usermod -aG docker lanebox
   sudo install -d -m 0750 -o lanebox -g lanebox /var/lib/lanebox /etc/lanebox
   ```

2. Place secrets in `/etc/lanebox/lanebox.env` (`chmod 0640`):

   ```env
   LANEBOX_ADMIN_TOKEN=replace-with-strong-random-token
   ```

3. Install [`deploy/lanebox.service`](../deploy/lanebox.service) and start it:

   ```bash
   sudo cp deploy/lanebox.service /etc/systemd/system/lanebox.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now lanebox
   sudo systemctl status lanebox
   ```

If LaneBox needs to access SSH keys or Git repositories in `/home/...`, add the appropriate paths to `ReadWritePaths=` or set `ProtectHome=read-only` in an override drop-in (`systemctl edit lanebox`).

### Containerized Control Plane

When running the control plane itself inside Docker, bind-mount the Docker socket (`/var/run/docker.sock`) and persistent SQLite volume (`/var/lib/lanebox`), and expose port `18099` only on loopback (`127.0.0.1:18099:18099`) behind Nginx.

## 3. Multi-Node SSH Worker Pool

1. Provision each worker node once with [`runtime/bootstrap-worker.sh`](../runtime/bootstrap-worker.sh).
2. Configure key-based SSH from the control-plane host to each `ssh://<user>@<ip>` node in `cluster.nodes`.
3. Add node routing rules to your edge Nginx configuration via [`runtime/lanectl-node.sh`](../runtime/lanectl-node.sh) and [`runtime/nginx/render_nginx.py`](../runtime/nginx/render_nginx.py).
4. During remote deploys (`mode: ssh`), LaneBox creates `/opt/lanebox/artifacts/<service>/<tag>`, transfers the built artifact over `scp`, and launches the container remotely with `--add-host=host.docker.internal:host-gateway` (or `--network host` when `network_mode: host` is configured). Teardown prunes both the remote container and its staged artifact directory.

## 4. Network Modes & Service Port Mapping

Per-service settings under `services.backend.<name>` control how containers bind and reach the control plane:

- `network_mode: bridge` (default): maps `127.0.0.1:<allocated_host_port>:<container_port>` (default `container_port: 8080`) and exports `LANEBOX_CONTROL_URL=http://host.docker.internal:<port>`.
- `network_mode: host`: launches with `--network host` and exports `SERVER_PORT=<allocated_host_port>` and `LANEBOX_CONTROL_URL=http://127.0.0.1:<port>`.
- `builder: custom_shell` + `build_args`: runs an arbitrary local build script/command and packages any non-JAR binary or custom output directory alongside standard `maven`/`gradle`/`npm` builds.

## 5. Edge Nginx, Frontend Static Bundles & Local TLS

Render dynamic swimlane upstreams and optional deployed frontend static overrides:

```bash
python3 runtime/nginx/render_nginx.py \
  --config /etc/lanebox/lanebox.yaml \
  --frontends-root /var/lib/lanebox/workspace/frontends \
  --out /etc/nginx/conf.d/lanebox.conf
nginx -t && nginx -s reload
```

When `--frontends-root` is provided, subdomain requests `<tag>.<base_domain>` (`$subdomain_lane`) resolve static assets under `<frontends-root>/<tag>/` via `try_files` and fall back via `error_page 404 = @upstream_fallback` to `upstream_gateway` with `X-Lane-Tag`.

For wildcard `*.lane.example.test` HTTPS in internal test labs without external ACME DNS challenges, use [`runtime/nginx/tls-ca.sh`](../runtime/nginx/tls-ca.sh) to mint a local Root CA + wildcard leaf certificate.

## 6. Zero-Nacos Dynamic Spring Cloud Routing vs. Nacos

Services using [`adapters/spring-lane-starter`](../adapters/spring-lane-starter/README.md) support two routing modes:

1. **Dynamic Control-Plane Sync (Recommended, zero-Nacos)**: configure `lanebox.control-plane-url` (for example `http://127.0.0.1:18099` or `${LANEBOX_CONTROL_URL:}`), optional `lanebox.control-plane-token`, and `lanebox.sync-interval-ms=3000`. `LaneServiceRouter` polls `/api/v1/routes` (or loopback `/internal/routes`) and hot-swaps active `(service, tag) -> http://host:port` endpoints in memory.
2. **Static / Config-Server Overrides**: configure `lanebox.routes.<service>.<tag>=http://...` in `application.yaml` or external configuration centers such as Nacos/Apollo.

## 7. Ephemeral PR Preview Lanes (GitHub Actions)

[`.github/workflows/pr-preview-lane.yml`](../.github/workflows/pr-preview-lane.yml) is a reusable template that deploys an isolated lane for every pull request, smoke-checks it, keeps one sticky comment updated with the preview URL, and tears the lane down when the PR closes or merges.

Configure it once per repository:

- Repository variable `LANEBOX_URL`: control-plane base URL, for example `https://lanebox.example.test`.
- Repository secret `LANEBOX_TOKEN`: API token with deploy and teardown permissions.
- Optional variables: `LANEBOX_SERVICES` (comma-separated services to deploy, required for previews), `LANEBOX_SMOKE_PATH` (default `/`), `LANEBOX_SMOKE_SERVICE` (defaults to the first service), `LANEBOX_DOMAIN` (defaults to the domain reported by `/api/v1/health`), `LANEBOX_PREVIEW_SCHEME` (default `https`), `LANECTL_URL` (defaults to the latest published `lanectl.py` release asset), and `LANEBOX_DEPLOY_TIMEOUT` (default `600`).

The lane tag is `pr-<number>`, so the preview URL is `https://pr-<number>.<base_domain>`. The workflow runs `plan --json`, `deploy --wait --json`, and `smoke --verify-service --json` using `cli/lanectl.py` when it is present in the checkout, otherwise it downloads the published `lanectl.py` release asset. Fork pull requests are skipped because GitHub does not expose repository secrets to them.

The same file can be called as a reusable workflow:

```yaml
jobs:
  preview:
    uses: RoyalXC/lanebox/.github/workflows/pr-preview-lane.yml@main
    with:
      pr_number: ${{ github.event.pull_request.number }}
      services: order-service,web
    secrets:
      LANEBOX_TOKEN: ${{ secrets.LANEBOX_TOKEN }}
```

## 8. Security Boundaries & Lifecycle Hygiene

See [`SECURITY.md`](../SECURITY.md) for the full threat model. Production essentials:

- Keep `--host 127.0.0.1` on `python3 -m lanebox serve` and terminate TLS/external traffic in Nginx.
- All `/internal/*` routes strip/reject requests bearing `X-Forwarded-For` or `X-Real-IP` headers and only accept loopback or explicit `security.trusted_internal_cidrs`.
- Enable `cluster.auto_teardown_merged: true` (optionally with `cluster.merged_grace_minutes: 30`) so `monitor.py` reaps merged lanes safely and runs disk quota artifact GC (`cluster.artifact_max_per_service` / `artifact_max_total_mb`).
- See [`docs/PLUGINS.md`](./PLUGINS.md) for wiring Forward-Auth, ABI-guarded `maven_fast_patch`, SSE streams, RocketMQ replay bridge, and Nginx extensions.
