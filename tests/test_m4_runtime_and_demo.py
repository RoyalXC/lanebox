from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from lanebox.config import load_config
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.store.instances_repo import InstancesRepo
from lanebox.store.sqlite_store import SQLiteStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class M4RuntimeAndDemoTests(unittest.TestCase):
    def test_runtime_driver_file_logs_and_custom_container_name(self) -> None:
        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        with tempfile.TemporaryDirectory(prefix="lanebox-m4-logs-") as td:
            tmp = Path(td)
            log_file = tmp / "order.log"
            log_file.write_text(
                "\n".join(
                    [
                        "INFO startup complete",
                        "WARN connection retry Authorization: Bearer verysecretvalue1234",
                        "ERROR database failed password=supersecretval timeout=10ms",
                        "ERROR database failed timeout=20ms",
                    ]
                ),
                encoding="utf-8",
            )
            instances = InstancesRepo(tmp / "instances.json")
            instances.update(
                lambda d: d["backend"].__setitem__(
                    "order-service:feat-a",
                    {
                        "service": "order-service",
                        "tag": "feat-a",
                        "container_name": "custom-order-feat-a",
                        "log_file": str(log_file),
                    },
                )
            )
            store = SQLiteStore(tmp / "lanebox.db")
            called_cmds: list[list[str]] = []

            def _fake_runner(cmd, **_kwargs):
                called_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            drv = DockerRuntimeDriver(cfg, instances, store, runner=_fake_runner)

            # File-backed log tailing should avoid spawning docker logs
            code, payload = drv.fetch_logs("order-service", "feat-a", lines=50, level="ERROR")
            self.assertEqual(code, 200)
            self.assertEqual(payload["container"], "custom-order-feat-a")
            self.assertIn("password=***", payload["logs"])
            self.assertNotIn("supersecretval", payload["logs"])
            self.assertEqual(called_cmds, [])

            scode, spayload = drv.summarize_logs("order-service", "feat-a")
            self.assertEqual(scode, 200)
            self.assertEqual(spayload["error_count"], 2)
            self.assertEqual(spayload["warn_count"], 1)
            self.assertTrue(spayload["top_errors"])

            # sleep_service should honor custom container_name
            wcode, _ = drv.sleep_service("order-service", "feat-a", operator="alice")
            self.assertEqual(wcode, 200)
            self.assertIn(["docker", "stop", "-t", "10", "custom-order-feat-a"], called_cmds)

    def test_render_nginx_config_and_seed_demo_idempotent(self) -> None:
        render_mod = _load_module("lanebox_render_nginx", REPO_ROOT / "runtime" / "nginx" / "render_nginx.py")
        seed_mod = _load_module("lanebox_seed_demo", REPO_ROOT / "examples" / "spring-cloud-demo" / "seed_demo.py")

        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        conf = render_mod.render_nginx_config(cfg, tls=False)
        self.assertIn("lane.example.test", conf)
        self.assertIn("proxy_set_header X-Lane-Tag $effective_lane_tag;", conf)
        self.assertIn("sub_filter '</body>'", conf)
        self.assertIn("/__lanebox/assets/overlay/lane-overlay.js", conf)

        tls_conf = render_mod.render_nginx_config(cfg, tls=True)
        self.assertIn("listen 443 ssl;", tls_conf)
        self.assertIn("return 301 https://$host$request_uri;", tls_conf)

        with tempfile.TemporaryDirectory(prefix="lanebox-seed-") as td:
            data_dir = Path(td)
            seed_mod.seed_demo_state(data_dir, order_host="127.0.0.1", order_port=8083)
            seed_mod.seed_demo_state(data_dir, order_host="127.0.0.1", order_port=8083)

            repo = InstancesRepo(data_dir / "instances.json")
            store = SQLiteStore(data_dir / "lanebox.db")
            doc = repo.read()
            meta = doc["backend"]["demo-order-service:feat-order"]
            self.assertEqual(meta["xxl_port"], 8083)
            ex = store.get_xxl_executor("demo-order-service", "feat-order")
            self.assertIsNotNone(ex)
            assert ex is not None
            self.assertEqual(ex["port"], 8083)
            self.assertEqual(len(store.list_jobs()), 1)
            self.assertEqual(len(store.list_audit()), 1)
