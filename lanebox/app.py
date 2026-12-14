"""Main entry point for LaneBox control plane CLI (`validate`, `serve`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

from .api.server import LaneBoxContext, create_http_server
from .auth.forward_auth import CompositeAuthProvider, ForwardAuthProvider
from .auth.local_token import LocalTokenAuthProvider
from .config import load_config
from .core.deploy_pipeline import DeployPipeline
from .core.deploy_worker import DeployWorker
from .core.monitor import LaneMonitor
from .core.runtime_driver import DockerRuntimeDriver
from .core.scheduler import NodeScheduler
from .core.xxl_coordinator import XxlJobCoordinator
from .plugins.mq.rocketmq import RocketMqWorkbenchPlugin
from .plugins.notifiers.webhook import WebhookNotifier
from .plugins.registries.config_proxy import ConfigRewriteRule, SpringConfigProxyAdapter
from .plugins.registries.nacos import NacosRegistryAdapter
from .plugins.registry import load_plugin_modules
from .plugins.vcs import GitHubMergeDetector, GitLabMergeDetector, GitLocalMergeDetector, GitSSHMergeDetector
from .store.instances_repo import InstancesRepo
from .store.sqlite_store import SQLiteStore


def build_merge_detectors(vcs_cfg: dict, plugin_detectors: list[object] | None = None) -> list[object]:
    """Build monitor detectors, keeping configured SSH mode authoritative and fail-closed."""
    vtype = str(vcs_cfg.get("type") or "").strip().lower()
    if vtype == "git_ssh":
        repositories = vcs_cfg.get("repositories")
        return [
            GitSSHMergeDetector(
                repositories if isinstance(repositories, dict) else {},
                target_branch=str(vcs_cfg.get("target_branch") or "master"),
            )
        ]

    detectors = list(plugin_detectors or [])
    if vtype == "gitlab" and vcs_cfg.get("api_url"):
        detectors.append(
            GitLabMergeDetector(
                str(vcs_cfg.get("api_url")),
                vcs_cfg.get("projects") or str(vcs_cfg.get("project_path") or ""),
                token_env=str(vcs_cfg.get("token_env") or "GITLAB_TOKEN"),
                target_branch=str(vcs_cfg.get("target_branch") or "main"),
            )
        )
    elif vtype == "github" and vcs_cfg.get("repos"):
        detectors.append(
            GitHubMergeDetector(
                vcs_cfg.get("repos"),
                api_url=str(vcs_cfg.get("api_url") or "https://api.github.com"),
                token_env=str(vcs_cfg.get("token_env") or "GITHUB_TOKEN"),
                target_branch=str(vcs_cfg.get("target_branch") or "main"),
            )
        )
    detectors.append(GitLocalMergeDetector())
    return detectors


def build_context(
    config_path: Path,
    data_dir: Path,
    *,
    control_port: int = 18099,
    health_timeout: int = 30,
) -> LaneBoxContext:
    cfg = load_config(config_path)
    store = SQLiteStore(data_dir / "lanebox.db")
    instances = InstancesRepo(data_dir / "instances.json")
    work_dir = data_dir / "workspace"
    job_logs_dir = data_dir / "job-logs"
    artifacts_root = work_dir / "artifacts"

    plugin_registry = load_plugin_modules(cfg.plugins.modules, cfg)
    auth_providers: list[object] = []
    if cfg.security.auth_mode in {"forward_auth", "hybrid"}:
        auth_providers.append(
            ForwardAuthProvider(
                trusted_cidrs=cfg.security.trusted_internal_cidrs,
                user_header=cfg.security.forward_auth_user_header,
                role_header=cfg.security.forward_auth_role_header,
                admin_users=cfg.security.forward_auth_admin_users,
            )
        )
    auth_providers.extend(plugin_registry.auth_providers)
    if cfg.security.auth_mode != "forward_auth":
        auth_providers.append(LocalTokenAuthProvider(store, admin_token_env=cfg.security.admin_token_env))
    auth = CompositeAuthProvider(auth_providers)

    web_dir = Path(__file__).resolve().parent / "web"
    dash_url = f"https://deploy.{cfg.project.base_domain}"
    notifiers = [WebhookNotifier(p, store, dashboard_url=dash_url) for p in cfg.notifications.providers]
    runtime = DockerRuntimeDriver(cfg, instances, store, container_hooks=plugin_registry.container_hooks)
    scheduler = NodeScheduler(cfg)
    nacos_cfg = cfg.adapters.get("nacos") or {}
    nacos = (
        NacosRegistryAdapter(
            server_addr=str(nacos_cfg.get("server_addr") or ""),
            namespace=str(nacos_cfg.get("namespace") or ""),
            lane_header=cfg.routing.lane_header,
        )
        if nacos_cfg.get("enabled")
        else None
    )
    worker = DeployWorker(
        cfg,
        store,
        instances,
        runtime,
        scheduler,
        workspace_root=work_dir,
        control_port=control_port,
        plugin_registry=plugin_registry,
        job_logs_dir=job_logs_dir,
        nacos=nacos,
        health_timeout=health_timeout,
    )
    pipeline = DeployPipeline(cfg, store, notifiers=notifiers, worker_fn=worker.execute)
    xxl = XxlJobCoordinator(cfg, store, instances, runtime=runtime)
    mq_plugin = RocketMqWorkbenchPlugin(cfg)
    xxl_cfg = cfg.adapters.get("xxl_job") or {}
    cp_cfg = cfg.adapters.get("config_proxy") or {}
    cp_rules: list[ConfigRewriteRule] = []
    for raw_rule in cp_cfg.get("rules") or ():
        if isinstance(raw_rule, dict) and str(raw_rule.get("match_key_regex") or "").strip():
            cp_rules.append(
                ConfigRewriteRule(
                    match_key_regex=str(raw_rule["match_key_regex"]),
                    rewrite=str(raw_rule.get("rewrite") or ""),
                )
            )
    config_proxy = SpringConfigProxyAdapter(
        control_port=control_port,
        xxl_proxy_enabled=bool(xxl_cfg.get("enabled", True)),
        rules=tuple(cp_rules),
    )
    return LaneBoxContext(
        cfg=cfg,
        store=store,
        instances=instances,
        auth=auth,
        web_dir=web_dir,
        runtime=runtime,
        scheduler=scheduler,
        pipeline=pipeline,
        xxl=xxl,
        mq_plugin=mq_plugin,
        work_dir=work_dir,
        job_logs_dir=job_logs_dir,
        artifacts_root=artifacts_root,
        plugin_registry=plugin_registry,
        config_proxy=config_proxy,
        nacos=nacos,
        notifiers=notifiers,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lanebox", description="LaneBox control plane CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate lanebox.yaml configuration")
    p_val.add_argument("--config", required=True, help="Path to lanebox.yaml")

    p_init = sub.add_parser("init", help="Generate a starter lanebox.yaml file")
    p_init.add_argument("--project", default="my-team-lanes", help="Project name")
    p_init.add_argument("--domain", default="lane.example.test", help="Wildcard base domain")
    p_init.add_argument("--out", default="./lanebox.yaml", help="Target output YAML path")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing output file")

    p_srv = sub.add_parser("serve", help="Start LaneBox HTTP control plane")
    p_srv.add_argument("--config", required=True, help="Path to lanebox.yaml")
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=18099, help="Listen port (default 18099)")
    p_srv.add_argument("--data-dir", default="./data", help="State directory for SQLite and instances.json")
    p_srv.add_argument(
        "--monitor-interval",
        type=float,
        default=30.0,
        help="Background health/TTL monitor interval in seconds (0 disables)",
    )

    args = parser.parse_args(argv)
    if args.command == "init":
        proj = str(args.project or "").strip()
        dom = str(args.domain or "").strip().lower().lstrip(".")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", proj):
            print(f"Invalid --project name: {proj!r}", file=sys.stderr)
            return 2
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{1,127}", dom):
            print(f"Invalid --domain: {dom!r}", file=sys.stderr)
            return 2
        out_path = Path(args.out).expanduser().resolve()
        if out_path.exists() and not args.force:
            print(f"File already exists: {out_path} (pass --force to overwrite)", file=sys.stderr)
            return 2
        tmpl_path = Path(__file__).resolve().parent.parent / "lanebox.example.yaml"
        if tmpl_path.is_file():
            content = tmpl_path.read_text(encoding="utf-8")
            content = content.replace("name: acme-test-lanes", f"name: {proj}")
            content = content.replace("lane.example.test", dom)
        else:
            content = (
                "project:\n"
                f"  name: {proj}\n"
                f"  base_domain: {dom}\n"
                "  upstream_gateway: http://127.0.0.1:8080\n"
                "  smoke_ingress_base: http://127.0.0.1:8080\n"
                "  default_entry_path: /\n"
                "  ttl_days: 3\n"
                "routing:\n"
                "  lane_header: X-Lane-Tag\n"
                "  tag_sources: [subdomain, header, cookie]\n"
                "security:\n"
                "  auth_mode: local_token\n"
                "  admin_token_env: LANEBOX_ADMIN_TOKEN\n"
                "  enable_local_ca: true\n"
                "cluster:\n"
                "  min_free_mem_mb: 1536\n"
                "  nodes:\n"
                "    - id: node-1\n"
                "      mode: local\n"
                "      ip: 127.0.0.1\n"
                "      max_containers: 8\n"
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
        print(f"Initialized LaneBox config at {out_path}")
        return 0

    cfg_path = Path(args.config).expanduser().resolve()
    if args.command == "validate":
        try:
            cfg = load_config(cfg_path)
        except Exception as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        print(
            f"Valid LaneBox config: project={cfg.project.name} base_domain={cfg.project.base_domain} "
            f"backend={len(cfg.backend_services)} frontend={len(cfg.frontend_services)}"
        )
        return 0

    if args.command == "serve":
        ctx = build_context(cfg_path, Path(args.data_dir).expanduser().resolve(), control_port=args.port)
        httpd = create_http_server(ctx, host=args.host, port=args.port)
        if ctx.plugin_registry is not None:
            for hook_fn in ctx.plugin_registry.startup_hooks:
                hook_fn(ctx)
        monitor: LaneMonitor | None = None
        if float(args.monitor_interval or 0) > 0:
            assert ctx.runtime is not None and ctx.scheduler is not None
            vcs_cfg = ctx.cfg.adapters.get("vcs") or {}
            plugin_detectors = list(ctx.plugin_registry.merge_detectors) if ctx.plugin_registry else []
            detectors = build_merge_detectors(vcs_cfg, plugin_detectors)
            monitor = LaneMonitor(
                ctx.cfg,
                ctx.store,
                ctx.instances,
                ctx.runtime,
                ctx.scheduler,
                notifiers=ctx.notifiers,
                merge_detectors=detectors,
                artifacts_root=ctx.artifacts_root,
                interval_sec=float(args.monitor_interval),
                work_dir=ctx.work_dir,
                merge_dry_run=bool(vcs_cfg.get("dry_run", False)),
            )
            monitor.start()
        print(f"LaneBox control plane listening on http://{args.host}:{args.port}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if monitor is not None:
                monitor.stop()
            httpd.server_close()
        return 0

    return 1
