from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request

from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import ClusterNodeConfig, validate_config_dict
from lanebox.core import scheduler as sched_mod
from lanebox.core.scheduler import (
    NodeScheduler,
    _build_remote_probe_script,
    _parse_proc_stat_cpu,
    _read_local_cpu_percent,
    _read_local_loadavg,
    _read_local_system_metrics,
    _reset_cpu_stat_cache,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_METRIC_KEYS = {
    "mem_available_mb",
    "mem_total_mb",
    "swap_total_mb",
    "swap_free_mb",
    "swap_used_mb",
    "disk_total_gb",
    "disk_used_gb",
    "disk_free_gb",
    "cpu_cores",
    "cpu_percent",
    "load1",
    "load5",
    "load15",
}

EXPECTED_NODE_KEYS = EXPECTED_METRIC_KEYS | {
    "node_id",
    "mode",
    "ip",
    "healthy",
    "container_count",
    "max_containers",
    "min_free_mem_mb",
}


class SchedulerMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-sched-")
        self.root = Path(self._tmp.name)
        _reset_cpu_stat_cache()

    def tearDown(self) -> None:
        _reset_cpu_stat_cache()
        self._tmp.cleanup()

    def _base_cfg(self, *, work_dir: str = ""):
        proj: dict[str, object] = {
            "name": "metrics-demo",
            "base_domain": "lane.example.test",
            "upstream_gateway": "http://127.0.0.1:8080",
            "smoke_ingress_base": "http://127.0.0.1:8080",
        }
        if work_dir:
            proj["work_dir"] = work_dir
        return validate_config_dict(
            {
                "project": proj,
                "security": {
                    "auth_mode": "local_token",
                    "admin_token_env": "LANEBOX_SCHED_TEST_TOKEN",
                },
                "cluster": {
                    "min_free_mem_mb": 512,
                    "container_prefix": "demo-lane",
                    "nodes": [
                        {"id": "node-1", "mode": "local", "ip": "127.0.0.1", "max_containers": 6},
                    ],
                },
            }
        )

    def _assert_metric_types(self, snap: dict[str, object]) -> None:
        for int_key in (
            "mem_available_mb",
            "mem_total_mb",
            "swap_total_mb",
            "swap_free_mb",
            "swap_used_mb",
            "cpu_cores",
            "container_count",
            "max_containers",
            "min_free_mem_mb",
        ):
            self.assertIsInstance(snap[int_key], int, int_key)
            self.assertNotIsInstance(snap[int_key], bool, int_key)
        for float_key in (
            "disk_total_gb",
            "disk_used_gb",
            "disk_free_gb",
            "cpu_percent",
            "load1",
            "load5",
            "load15",
        ):
            self.assertIsInstance(snap[float_key], float, float_key)

    def test_local_proc_meminfo_and_swap_parsing(self) -> None:
        meminfo = self.root / "meminfo"
        meminfo.write_text(
            "MemTotal:       16384000 kB\n"
            "MemAvailable:    8192000 kB\n"
            "SwapTotal:       4194304 kB\n"
            "SwapFree:        3145728 kB\n",
            encoding="utf-8",
        )
        missing_stat = self.root / "no-stat"
        with (
            patch.object(sched_mod, "_PROC_MEMINFO", meminfo),
            patch.object(sched_mod, "_PROC_STAT", missing_stat),
            patch.object(sched_mod.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100 * 1024**3, 40 * 1024**3, 60 * 1024**3)),
            patch.object(sched_mod.os, "getloadavg", return_value=(1.234, 2.345, 3.456)),
        ):
            metrics = _read_local_system_metrics(256, disk_path=self.root)
        self.assertEqual(set(metrics.keys()), EXPECTED_METRIC_KEYS)
        self.assertEqual(metrics["mem_total_mb"], 16000)
        self.assertEqual(metrics["mem_available_mb"], 8000)
        self.assertEqual(metrics["swap_total_mb"], 4096)
        self.assertEqual(metrics["swap_free_mb"], 3072)
        self.assertEqual(metrics["swap_used_mb"], 1024)
        self.assertEqual(metrics["load1"], 1.23)
        self.assertEqual(metrics["load5"], 2.35)
        self.assertEqual(metrics["load15"], 3.46)
        self.assertEqual(metrics["cpu_percent"], 0.0)

        # SwapFree > SwapTotal clamps swap_used_mb to 0.
        meminfo.write_text(
            "MemTotal:       8192000 kB\n"
            "MemAvailable:   4096000 kB\n"
            "SwapTotal:      1024000 kB\n"
            "SwapFree:       2048000 kB\n",
            encoding="utf-8",
        )
        with (
            patch.object(sched_mod, "_PROC_MEMINFO", meminfo),
            patch.object(sched_mod, "_PROC_STAT", missing_stat),
        ):
            clamped = _read_local_system_metrics(256)
        self.assertEqual(clamped["swap_total_mb"], 1000)
        self.assertEqual(clamped["swap_free_mb"], 2000)
        self.assertEqual(clamped["swap_used_mb"], 0)

        # Missing swap lines default to 0.
        meminfo.write_text(
            "MemTotal:       8192000 kB\n"
            "MemAvailable:   4096000 kB\n",
            encoding="utf-8",
        )
        with (
            patch.object(sched_mod, "_PROC_MEMINFO", meminfo),
            patch.object(sched_mod, "_PROC_STAT", missing_stat),
        ):
            no_swap = _read_local_system_metrics(256)
        self.assertEqual(no_swap["swap_total_mb"], 0)
        self.assertEqual(no_swap["swap_free_mb"], 0)
        self.assertEqual(no_swap["swap_used_mb"], 0)

    def test_local_proc_stat_cpu_percent_cold_warm_same_jiffy_and_missing(self) -> None:
        # Guest and guest_nice columns (9th/10th) and per-core cpu0 lines must be ignored.
        parsed = _parse_proc_stat_cpu(
            "cpu  100 0 50 800 50 0 0 0 999 888\n"
            "cpu0 50 0 25 400 25 0 0 0 0 0\n"
        )
        self.assertEqual(parsed, (1000, 850))

        stat_file = self.root / "stat"
        stat_file.write_text(
            "cpu  100 0 50 800 50 0 0 0 100 50\n"
            "cpu0 50 0 25 400 25 0 0 0 0 0\n",
            encoding="utf-8",
        )
        sleeps: list[float] = []

        def _advance_on_sleep(delay: float) -> None:
            sleeps.append(delay)
            # delta total = 100, delta idle = 50 -> 50.0%
            stat_file.write_text(
                "cpu  140 0 60 845 55 0 0 0 999 999\n"
                "cpu0 70 0 30 422 28 0 0 0 0 0\n",
                encoding="utf-8",
            )

        pct_cold = _read_local_cpu_percent(stat_path=stat_file, sleep_fn=_advance_on_sleep)
        self.assertEqual(pct_cold, 50.0)
        self.assertEqual(sleeps, [0.1])

        # Warm cache: advance total by 200 and idle by 149 -> busy 51 -> 25.5% with zero sleep.
        stat_file.write_text(
            "cpu  175 0 76 984 65 0 0 0 0 0\n",
            encoding="utf-8",
        )
        sleeps.clear()
        pct_warm = _read_local_cpu_percent(stat_path=stat_file, sleep_fn=_advance_on_sleep)
        self.assertEqual(pct_warm, 25.5)
        self.assertEqual(sleeps, [])

        # Same jiffy (delta_total == 0) preserves last percentage without sleeping.
        pct_same = _read_local_cpu_percent(stat_path=stat_file, sleep_fn=_advance_on_sleep)
        self.assertEqual(pct_same, 25.5)
        self.assertEqual(sleeps, [])

        # Counter reset (cur_total < prev_total) resets cleanly to 0.0.
        stat_file.write_text("cpu  10 0 10 80 0 0 0 0\n", encoding="utf-8")
        pct_reset = _read_local_cpu_percent(stat_path=stat_file, sleep_fn=_advance_on_sleep)
        self.assertEqual(pct_reset, 0.0)
        self.assertEqual(sleeps, [])

        # Missing /proc/stat (e.g. non-Linux) returns 0.0 without sleeping.
        _reset_cpu_stat_cache()
        missing = self.root / "missing-stat"
        pct_missing = _read_local_cpu_percent(stat_path=missing, sleep_fn=_advance_on_sleep)
        self.assertEqual(pct_missing, 0.0)
        self.assertEqual(sleeps, [])

    def test_local_loadavg_sources_and_fallbacks(self) -> None:
        with patch.object(sched_mod.os, "getloadavg", return_value=(0.456, 1.2, 3.987)):
            self.assertEqual(_read_local_loadavg(), (0.46, 1.2, 3.99))

        loadavg_file = self.root / "loadavg"
        loadavg_file.write_text("1.114 2.226 3.331 1/120 4567\n", encoding="utf-8")
        with patch.object(sched_mod.os, "getloadavg", side_effect=OSError("unavailable")):
            self.assertEqual(_read_local_loadavg(loadavg_path=loadavg_file), (1.11, 2.23, 3.33))

        with patch.object(sched_mod.os, "getloadavg", side_effect=OSError("unavailable")):
            self.assertEqual(_read_local_loadavg(loadavg_path=self.root / "missing-loadavg"), (0.0, 0.0, 0.0))

    def test_configurable_disk_path_and_project_work_dir_validation(self) -> None:
        work_dir = self.root / "workspace"
        work_dir.mkdir()
        seen_paths: list[str] = []

        def _fake_disk_usage(path: str):
            seen_paths.append(path)
            if path == str(work_dir):
                return shutil._ntuple_diskusage(200 * 1024**3, 50 * 1024**3, 150 * 1024**3)
            return shutil._ntuple_diskusage(100 * 1024**3, 25 * 1024**3, 75 * 1024**3)

        with (
            patch.object(sched_mod.shutil, "disk_usage", side_effect=_fake_disk_usage),
            patch.object(sched_mod, "_PROC_STAT", self.root / "no-stat"),
        ):
            m_cfg = _read_local_system_metrics(512, disk_path=work_dir)
            m_miss = _read_local_system_metrics(512, disk_path=self.root / "does-not-exist")
        self.assertEqual(seen_paths, [str(work_dir), "/"])
        self.assertEqual((m_cfg["disk_total_gb"], m_cfg["disk_used_gb"], m_cfg["disk_free_gb"]), (200.0, 50.0, 150.0))
        self.assertEqual((m_miss["disk_total_gb"], m_miss["disk_used_gb"], m_miss["disk_free_gb"]), (100.0, 25.0, 75.0))

        # OSError when probing existing path falls back to "/".
        err_seen: list[str] = []

        def _failing_disk_usage(path: str):
            err_seen.append(path)
            if path == str(work_dir):
                raise OSError("mount unreadable")
            return shutil._ntuple_diskusage(80 * 1024**3, 20 * 1024**3, 60 * 1024**3)

        with (
            patch.object(sched_mod.shutil, "disk_usage", side_effect=_failing_disk_usage),
            patch.object(sched_mod, "_PROC_STAT", self.root / "no-stat"),
        ):
            m_fb = _read_local_system_metrics(512, disk_path=work_dir)
        self.assertEqual(err_seen, [str(work_dir), "/"])
        self.assertEqual((m_fb["disk_total_gb"], m_fb["disk_used_gb"], m_fb["disk_free_gb"]), (80.0, 20.0, 60.0))

        # NodeScheduler reads cfg.project.work_dir and rejects unsafe values in config validation.
        cfg = self._base_cfg(work_dir=str(work_dir))
        self.assertEqual(cfg.project.work_dir, str(work_dir))
        with patch.object(sched_mod, "_read_local_system_metrics", return_value={k: 0.0 if k.endswith(("_gb", "_percent")) or k.startswith("load") else 1 for k in EXPECTED_METRIC_KEYS}) as mock_read:
            fake_rt = SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
            NodeScheduler(cfg).probe_node(cfg.cluster.nodes[0], runtime=fake_rt)
        mock_read.assert_called_once_with(512, disk_path=str(work_dir))

        cfg_no_wd = self._base_cfg()
        with patch.object(sched_mod, "_read_local_system_metrics", return_value={k: 0.0 if k.endswith(("_gb", "_percent")) or k.startswith("load") else 1 for k in EXPECTED_METRIC_KEYS}) as mock_read2:
            fake_rt = SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
            NodeScheduler(cfg_no_wd).probe_node(cfg_no_wd.cluster.nodes[0], runtime=fake_rt)
        mock_read2.assert_called_once_with(512, disk_path="/")

        with self.assertRaises(ValueError):
            validate_config_dict({"project": {"base_domain": "lane.example.test", "work_dir": "/opt/../secret"}})
        with self.assertRaises(ValueError):
            validate_config_dict({"project": {"base_domain": "lane.example.test", "work_dir": "/opt/app\nbad"}})

    def test_remote_ssh_probe_full_partial_and_error_fallbacks(self) -> None:
        custom_dir = "/opt/demo-workspace"
        cfg = self._base_cfg(work_dir=custom_dir)
        node = ClusterNodeConfig(id="node-2", mode="ssh", ip="10.20.30.40", max_containers=5)
        sched = NodeScheduler(cfg)

        # Generated POSIX shell script uses configured disk path with "/" fallback and passes sh -n.
        script = _build_remote_probe_script("demo-lane", disk_path=custom_dir)
        self.assertIn("MemAvailable", script)
        self.assertIn("/opt/demo-workspace", script)
        self.assertIn('[ -e "$_d" ] || _d=/', script)
        self.assertIn('printf "%.0f %.0f\\n"', script)
        syntax = subprocess.run(["sh", "-n", "-c", script], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        # Full 8-section probe output.
        kb_gb = 1024 * 1024
        full_stdout = (
            "12288\n---\n"
            "3\n---\n"
            "32768\n---\n"
            f"{200 * kb_gb} {80 * kb_gb} {120 * kb_gb}\n---\n"
            "8\n---\n"
            "1.546 2.341 3.789\n---\n"
            "4096 3072 1024\n---\n"
            "37.46\n"
        )
        seen_cmds: list[list[str]] = []

        def _full_run(_node, cmd, timeout=6):  # noqa: ARG001
            seen_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout=full_stdout, stderr="")

        snap = sched.probe_node(node, runtime=SimpleNamespace(run_on_node=_full_run))
        self.assertEqual(set(snap.keys()), EXPECTED_NODE_KEYS)
        self.assertTrue(snap["healthy"])
        self._assert_metric_types(snap)
        self.assertEqual(snap["mem_available_mb"], 12288)
        self.assertEqual(snap["container_count"], 3)
        self.assertEqual(snap["mem_total_mb"], 32768)
        self.assertEqual(snap["disk_total_gb"], 200.0)
        self.assertEqual(snap["disk_used_gb"], 80.0)
        self.assertEqual(snap["disk_free_gb"], 120.0)
        self.assertEqual(snap["cpu_cores"], 8)
        self.assertEqual(snap["load1"], 1.55)
        self.assertEqual(snap["load5"], 2.34)
        self.assertEqual(snap["load15"], 3.79)
        self.assertEqual(snap["swap_total_mb"], 4096)
        self.assertEqual(snap["swap_free_mb"], 3072)
        self.assertEqual(snap["swap_used_mb"], 1024)
        self.assertEqual(snap["cpu_percent"], 37.5)
        self.assertIn("/opt/demo-workspace", seen_cmds[0][2])

        # Legacy/partial 2-section output preserves defaults.
        partial_rt = SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="8192\n---\n2\n", stderr=""))
        p_snap = sched.probe_node(node, runtime=partial_rt)
        self.assertEqual(set(p_snap.keys()), EXPECTED_NODE_KEYS)
        self._assert_metric_types(p_snap)
        self.assertEqual(p_snap["mem_available_mb"], 8192)
        self.assertEqual(p_snap["container_count"], 2)
        self.assertEqual(p_snap["swap_total_mb"], 0)
        self.assertEqual(p_snap["swap_free_mb"], 0)
        self.assertEqual(p_snap["swap_used_mb"], 0)
        self.assertEqual(p_snap["load5"], 0.0)
        self.assertEqual(p_snap["load15"], 0.0)
        self.assertEqual(p_snap["cpu_percent"], 0.0)

        # 2-column swap computes swap_used_mb; out-of-range/NaN cpu_percent is bounded/defaulted.
        edge_stdout = "4096\n---\n1\n---\n8192\n---\n0 0 0\n---\n4\n---\n0.5\n---\n4096 1024\n---\n145.2\n"
        e_snap = sched.probe_node(
            node,
            runtime=SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=edge_stdout, stderr="")),
        )
        self.assertEqual(e_snap["swap_used_mb"], 3072)
        self.assertEqual(e_snap["load1"], 0.5)
        self.assertEqual(e_snap["load5"], 0.0)
        self.assertEqual(e_snap["load15"], 0.0)
        self.assertEqual(e_snap["cpu_percent"], 100.0)

        nan_stdout = "4096\n---\n1\n---\n8192\n---\n0 0 0\n---\n4\n---\n0.5 0.4 0.3\n---\n1024 512 bad\n---\nnan\n"
        n_snap = sched.probe_node(
            node,
            runtime=SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=nan_stdout, stderr="")),
        )
        self.assertEqual(n_snap["swap_used_mb"], 512)
        self.assertEqual(n_snap["cpu_percent"], 0.0)

        # Error fallbacks share the exact same base key set plus "error".
        no_rt_snap = sched.probe_node(node, runtime=None)
        self.assertFalse(no_rt_snap["healthy"])
        self.assertIn("error", no_rt_snap)
        self.assertEqual(set(no_rt_snap.keys()) - {"error"}, EXPECTED_NODE_KEYS)

        exc_rt = SimpleNamespace(run_on_node=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("ssh timeout")))
        exc_snap = sched.probe_node(node, runtime=exc_rt)
        self.assertFalse(exc_snap["healthy"])
        self.assertIn("ssh timeout", exc_snap["error"])
        self.assertEqual(set(exc_snap.keys()) - {"error"}, EXPECTED_NODE_KEYS)

        rc_rt = SimpleNamespace(run_on_node=lambda *_a, **_kw: SimpleNamespace(returncode=255, stdout="", stderr="connection refused"))
        rc_snap = sched.probe_node(node, runtime=rc_rt)
        self.assertFalse(rc_snap["healthy"])
        self.assertIn("connection refused", rc_snap["error"])
        self.assertEqual(set(rc_snap.keys()) - {"error"}, EXPECTED_NODE_KEYS)

    def test_status_and_nodes_api_expose_unified_metrics(self) -> None:
        cfg_file = self.root / "lanebox.yaml"
        cfg_file.write_text((REPO_ROOT / "lanebox.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        ctx = build_context(cfg_file, self.root / "data")
        ctx.cfg = replace(
            ctx.cfg,
            cluster=replace(
                ctx.cfg.cluster,
                nodes=(
                    ClusterNodeConfig(id="node-1", mode="local", ip="127.0.0.1", max_containers=8),
                    ClusterNodeConfig(id="node-2", mode="ssh", ip="10.20.30.40", max_containers=4),
                ),
            ),
        )
        ctx.scheduler.cfg = ctx.cfg
        kb_gb = 1024 * 1024
        remote_out = (
            "6144\n---\n1\n---\n16384\n---\n"
            f"{100 * kb_gb} {40 * kb_gb} {60 * kb_gb}\n---\n"
            "4\n---\n0.85 0.72 0.61\n---\n2048 1536 512\n---\n22.5\n"
        )
        orig_run = ctx.runtime.run_on_node

        def _mock_run_on_node(node: ClusterNodeConfig, cmd: list[str], *, timeout: int = 30):
            if node.mode == "ssh":
                return SimpleNamespace(returncode=0, stdout=remote_out, stderr="")
            return orig_run(node, cmd, timeout=timeout)

        srv = create_http_server(ctx, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        token = "sched-api-test-token"
        try:
            with (
                patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": token}, clear=False),
                patch.object(ctx.runtime, "run_on_node", side_effect=_mock_run_on_node),
            ):
                hdrs = {"Authorization": f"Bearer {token}"}
                with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/status", headers=hdrs), timeout=5) as r_st:
                    status_body = json.loads(r_st.read().decode("utf-8"))
                with urllib.request.urlopen(urllib.request.Request(f"{base}/api/v1/nodes", headers=hdrs), timeout=5) as r_nd:
                    nodes_body = json.loads(r_nd.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertTrue(status_body["ok"])
        self.assertTrue(nodes_body["ok"])
        self.assertEqual(status_body["nodes"], nodes_body["nodes"])
        self.assertEqual(len(status_body["nodes"]), 2)
        local_node, remote_node = status_body["nodes"]
        self.assertEqual(set(local_node.keys()), EXPECTED_NODE_KEYS)
        self.assertEqual(set(remote_node.keys()), EXPECTED_NODE_KEYS)
        self._assert_metric_types(local_node)
        self._assert_metric_types(remote_node)
        self.assertEqual(remote_node["swap_total_mb"], 2048)
        self.assertEqual(remote_node["swap_free_mb"], 1536)
        self.assertEqual(remote_node["swap_used_mb"], 512)
        self.assertEqual(remote_node["load1"], 0.85)
        self.assertEqual(remote_node["load5"], 0.72)
        self.assertEqual(remote_node["load15"], 0.61)
        self.assertEqual(remote_node["cpu_percent"], 22.5)
