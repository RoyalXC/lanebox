"""Main entry point for LaneBox control plane CLI (`validate`, `serve`)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .api.server import LaneBoxContext, create_http_server
from .auth.local_token import LocalTokenAuthProvider
from .config import load_config
from .store.instances_repo import InstancesRepo
from .store.sqlite_store import SQLiteStore


def build_context(config_path: Path, data_dir: Path) -> LaneBoxContext:
    cfg = load_config(config_path)
    store = SQLiteStore(data_dir / "lanebox.db")
    instances = InstancesRepo(data_dir / "instances.json")
    auth = LocalTokenAuthProvider(store, admin_token_env=cfg.security.admin_token_env)
    web_dir = Path(__file__).resolve().parent / "web"
    return LaneBoxContext(cfg=cfg, store=store, instances=instances, auth=auth, web_dir=web_dir)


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
        ctx = build_context(cfg_path, Path(args.data_dir).expanduser().resolve())
        httpd = create_http_server(ctx, host=args.host, port=args.port)
        print(f"LaneBox control plane listening on http://{args.host}:{args.port}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    return 1
