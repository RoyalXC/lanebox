"""Main entry point for LaneBox control plane CLI (`validate`, `serve`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .api.server import LaneBoxContext, create_http_server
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
from .plugins.registries.config_proxy import SpringConfigProxyAdapter
from .plugins.registries.nacos import NacosRegistryAdapter
from .store.instances_repo import InstancesRepo
from .store.sqlite_store import SQLiteStore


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
    auth = LocalTokenAuthProvider(store, admin_token_env=cfg.security.admin_token_env)
    web_dir = Path(__file__).resolve().parent / "web"
    dash_url = f"https://deploy.{cfg.project.base_domain}"
    notifiers = [WebhookNotifier(p, store, dashboard_url=dash_url) for p in cfg.notifications.providers]
    runtime = DockerRuntimeDriver(cfg, instances, store)
    scheduler = NodeScheduler(cfg)
    worker = DeployWorker(
        cfg,
        store,
        instances,
        runtime,
        scheduler,
        workspace_root=work_dir,
        control_port=control_port,
        health_timeout=health_timeout,
    )
    pipeline = DeployPipeline(cfg, store, notifiers=notifiers, worker_fn=worker.execute)
    xxl = XxlJobCoordinator(cfg, store, instances, runtime=runtime)
    mq_plugin = RocketMqWorkbenchPlugin(cfg)
    xxl_cfg = cfg.adapters.get("xxl_job") or {}
    config_proxy = SpringConfigProxyAdapter(
        control_port=control_port,
        xxl_proxy_enabled=bool(xxl_cfg.get("enabled", True)),
    )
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
        config_proxy=config_proxy,
        nacos=nacos,
        notifiers=notifiers,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lanebox", description="LaneBox control plane CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate lanebox.yaml configuration")
    p_val.add_argument("--config", required=True, help="Path to lanebox.yaml")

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
        monitor: LaneMonitor | None = None
        if float(args.monitor_interval or 0) > 0:
            assert ctx.runtime is not None and ctx.scheduler is not None
            monitor = LaneMonitor(
                ctx.cfg,
                ctx.store,
                ctx.instances,
                ctx.runtime,
                ctx.scheduler,
                notifiers=ctx.notifiers,
                interval_sec=float(args.monitor_interval),
                work_dir=ctx.work_dir,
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
