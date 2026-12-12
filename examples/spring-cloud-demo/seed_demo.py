#!/usr/bin/env python3
"""Idempotent seed script for the LaneBox Spring Boot 3 demo sandbox."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lanebox.store.instances_repo import InstancesRepo  # noqa: E402
from lanebox.store.sqlite_store import SQLiteStore  # noqa: E402


def seed_demo_state(
    data_dir: Path,
    *,
    order_host: str = "demo-order-service-feat-order",
    order_port: int = 8081,
    artifact_path: str = "/shared-artifacts/demo-order-service.jar",
    log_file: str = "/logs/demo-order-service-feat-order.log",
    container_name: str = "spring-cloud-demo-demo-order-service-feat-order-1",
) -> None:
    """Populate instances.json and lanebox.db with the demo feature lane state."""
    data_dir.mkdir(parents=True, exist_ok=True)
    repo = InstancesRepo(data_dir / "instances.json")
    store = SQLiteStore(data_dir / "lanebox.db")
    expires_at = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(timespec="seconds")

    def _apply(doc: dict[str, Any]) -> None:
        backend = doc.setdefault("backend", {})
        backend["demo-order-service:feat-order"] = {
            "service": "demo-order-service",
            "tag": "feat-order",
            "branch": "feat/order-discount",
            "commit": "a1b2c3d",
            "operator": "demo",
            "jvm_xmx": "256m",
            "node_id": "node-1",
            "container_status": "Up (healthy)",
            "container_name": container_name,
            "xxl_host": order_host,
            "xxl_port": int(order_port),
            "artifact_path": artifact_path,
            "log_file": log_file,
            "expires_at": expires_at,
        }

    repo.update(_apply)
    store.upsert_xxl_executor("demo-order-service", "feat-order", order_host, int(order_port), "demo-order-service")

    if not store.list_jobs(limit=1):
        store.upsert_job(
            "demo-seed-001",
            kind="backend",
            service="demo-order-service",
            branch="feat/order-discount",
            tag="feat-order",
            node_id="node-1",
            operator="demo",
            status="succeeded",
            stage="ready",
            commit_sha="a1b2c3d",
        )
    if not store.list_audit(limit=1):
        store.record_audit(
            "demo",
            "deploy_done",
            target="demo-order-service",
            tag="feat-order",
            node_id="node-1",
            detail="seeded demo lane branch=feat/order-discount commit=a1b2c3d",
            auth_source="seed",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed LaneBox demo state directory")
    parser.add_argument("--data-dir", required=True, help="Target state directory")
    parser.add_argument("--order-host", default="demo-order-service-feat-order", help="Feature order service host")
    parser.add_argument("--order-port", type=int, default=8081, help="Feature order service XXL port")
    parser.add_argument("--artifact-path", default="/shared-artifacts/demo-order-service.jar", help="Compiled JAR path")
    parser.add_argument("--log-file", default="/logs/demo-order-service-feat-order.log", help="Log file path")
    parser.add_argument(
        "--container-name",
        default="spring-cloud-demo-demo-order-service-feat-order-1",
        help="Container name for runtime inspection",
    )
    args = parser.parse_args(argv)
    seed_demo_state(
        Path(args.data_dir).expanduser().resolve(),
        order_host=args.order_host,
        order_port=args.order_port,
        artifact_path=args.artifact_path,
        log_file=args.log_file,
        container_name=args.container_name,
    )
    print(f"Seeded LaneBox demo state in {args.data_dir} (order={args.order_host}:{args.order_port})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
