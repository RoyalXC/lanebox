from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import load_config, validate_config_dict
from lanebox.core.runtime_driver import (
    DockerRuntimeDriver,
    LogStreamError,
    extract_line_timestamp,
    parse_time_spec,
)
from lanebox.core.smoke_probe import (
    compute_prometheus_http_delta,
    match_prometheus_uri,
    parse_prometheus_http_samples,
    run_smoke_probe,
    snapshot_prometheus_http_count,
    summarize_smoke_verification,
    verify_smoke_log,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LogsAndSmokeV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-v2-")
        self.root = Path(self._tmp.name)
        self.cfg = load_config(REPO_ROOT / "lanebox.example.yaml")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _new_ctx(self):
        return build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "data")

    def _register_instance(self, ctx, service: str = "order-service", tag: str = "feat-log", **extra) -> None:
        entry = {
            "service": service,
            "tag": tag,
            "branch": f"feat/{tag}",
            "node_id": "node-1",
            "container_name": f"lanebox-{service}-{tag}",
            "container_status": "Up 5m",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        entry.update(extra)
        ctx.instances.update(lambda d: d["backend"].__setitem__(f"{service}:{tag}", entry))

    def test_config_log_and_metrics_fields_validation(self) -> None:
        cfg = validate_config_dict(
            {
                "project": {"name": "logs-demo", "base_domain": "lane.example.test"},
                "cluster": {"log_mount_targets": ["/app/logs", "/var/log/svc"]},
                "services": {
                    "backend": {
                        "order-service": {
                            "repo_url": "https://example.com/order.git",
                            "log_dir": "/tmp/custom-logs/{service}/{tag}",
                            "log_mount_target": "/var/log/order",
                            "metrics_path": "/internal/metrics",
                        }
                    }
                },
            }
        )
        self.assertEqual(cfg.cluster.log_mount_targets, ("/app/logs", "/var/log/svc"))
        svc = cfg.backend_services["order-service"]
        self.assertEqual(svc.log_dir, "/tmp/custom-logs/{service}/{tag}")
        self.assertEqual(svc.log_mount_target, "/var/log/order")
        self.assertEqual(svc.metrics_path, "/internal/metrics")

        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "lane.example.test"},
                    "cluster": {"log_mount_targets": ["relative/logs"]},
                }
            )
        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "lane.example.test"},
                    "services": {"backend": {"order-service": {"log_dir": "/tmp/../etc"}}},
                }
            )
        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "lane.example.test"},
                    "services": {"backend": {"order-service": {"metrics_path": "http://evil.example.test/metrics"}}},
                }
            )

    def test_time_spec_and_line_timestamp_parsing(self) -> None:
        ref = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        dt_5m, cli_5m = parse_time_spec("5m", now=ref)
        self.assertEqual(dt_5m, ref - timedelta(minutes=5))
        self.assertEqual(cli_5m, "5m")

        dt_1d, cli_1d = parse_time_spec("1d", now=ref)
        self.assertEqual(dt_1d, ref - timedelta(days=1))
        self.assertEqual(cli_1d, "24h")

        dt_combo, cli_combo = parse_time_spec("1d2h30m", now=ref)
        self.assertEqual(dt_combo, ref - timedelta(hours=26, minutes=30))
        self.assertEqual(cli_combo, "26h30m")

        dt_tz, cli_tz = parse_time_spec("2026-12-30T18:30:00+08:00", now=ref)
        self.assertEqual(dt_tz, datetime(2026, 12, 30, 10, 30, 0, tzinfo=timezone.utc))
        self.assertEqual(cli_tz, "2026-12-30T18:30:00+08:00")

        # Space in place of unencoded '+' from query string
        dt_sp, cli_sp = parse_time_spec("2026-12-30T18:30:00 08:00", now=ref)
        self.assertEqual(dt_sp, dt_tz)
        self.assertEqual(cli_sp, "2026-12-30T18:30:00+08:00")

        for bad in ("", "-5m", "not-a-time", "0m"):
            with self.assertRaises(ValueError):
                parse_time_spec(bad, now=ref)

        self.assertEqual(
            extract_line_timestamp("2026-12-30T18:30:00.123+08:00 INFO ready"),
            datetime(2026, 12, 30, 10, 30, 0, 123000, tzinfo=timezone.utc),
        )
        self.assertEqual(
            extract_line_timestamp("[2026-12-30T10:30:00Z] WARN slow"),
            datetime(2026, 12, 30, 10, 30, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(extract_line_timestamp("    at com.example.Service.run(Service.java:42)"))

    def test_fetch_logs_docker_time_window_filter_order_regex_context_and_max_bytes(self) -> None:
        ctx = self._new_ctx()
        self._register_instance(ctx)
        cmds: list[list[str]] = []
        raw_stdout = "\n".join(
            [
                "line-0 INFO boot",
                "line-1 ERROR first-needle",
                "line-2 INFO after-first",
                "line-3 INFO mid",
                "line-4 ERROR second-needle",
                "line-5 INFO after-second",
                "line-6 ERROR third-needle",
                "line-7 INFO tail",
            ]
        )

        def _fake_runner(cmd: list[str], **_kw):
            cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_stdout, stderr="")

        drv = DockerRuntimeDriver(self.cfg, ctx.instances, ctx.store, runner=_fake_runner)

        # Filter-then-truncate ordering + +08:00 since/until + timestamps
        code, pay = drv.fetch_logs(
            "order-service",
            "feat-log",
            lines=2,
            level="ERROR",
            since="2026-12-30T10:00:00+08:00",
            until="2026-12-30T12:00:00+08:00",
            timestamps=True,
        )
        self.assertEqual(code, 200)
        self.assertEqual(pay["source"], "stdout")
        self.assertEqual(pay["source_file"], "docker-stdout")
        self.assertFalse(pay["fallback"])
        self.assertEqual(pay["since"], "2026-12-30T10:00:00+08:00")
        self.assertEqual(pay["until"], "2026-12-30T12:00:00+08:00")
        self.assertTrue(pay["timestamps"])
        self.assertEqual(pay["lines_returned"], 2)
        self.assertEqual(pay["line_count"], 2)
        self.assertEqual(pay["returned_lines"], 2)
        self.assertEqual(pay["logs"].splitlines(), ["line-4 ERROR second-needle", "line-6 ERROR third-needle"])

        last_cmd = cmds[-1]
        self.assertEqual(last_cmd[:2], ["docker", "logs"])
        self.assertNotIn("--tail", last_cmd)
        self.assertEqual(last_cmd[last_cmd.index("--since") + 1], "2026-12-30T10:00:00+08:00")
        self.assertEqual(last_cmd[last_cmd.index("--until") + 1], "2026-12-30T12:00:00+08:00")
        self.assertIn("--timestamps", last_cmd)

        # Without until, filtered stdout query retains wide --tail protection
        code_no_until, pay_no_until = drv.fetch_logs(
            "order-service",
            "feat-log",
            lines=2,
            level="ERROR",
            since="2026-12-30T10:00:00+08:00",
        )
        self.assertEqual(code_no_until, 200)
        self.assertEqual(pay_no_until["logs"].splitlines(), ["line-4 ERROR second-needle", "line-6 ERROR third-needle"])
        cmd_no_until = cmds[-1]
        self.assertIn("--tail", cmd_no_until)
        self.assertGreaterEqual(int(cmd_no_until[cmd_no_until.index("--tail") + 1]), 20000)
        self.assertNotIn("--until", cmd_no_until)

        # Explicit regression test: until + small lines=80 must omit --tail and slice in Python
        window_lines = [f"window-line-{i:03d} INFO payload" for i in range(164)]
        win_cmds: list[list[str]] = []

        def _win_runner(cmd: list[str], **_kw):
            win_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(window_lines), stderr="")

        drv_win = DockerRuntimeDriver(self.cfg, ctx.instances, ctx.store, runner=_win_runner)
        wc, wpay = drv_win.fetch_logs(
            "order-service",
            "feat-log",
            lines=80,
            since="2026-12-30T10:00:00+08:00",
            until="2026-12-30T10:30:00+08:00",
        )
        self.assertEqual(wc, 200)
        self.assertNotIn("--tail", win_cmds[-1])
        self.assertEqual(win_cmds[-1][win_cmds[-1].index("--until") + 1], "2026-12-30T10:30:00+08:00")
        self.assertEqual(wpay["line_count"], 80)
        returned_win = wpay["logs"].splitlines()
        self.assertEqual(returned_win[0], "window-line-084 INFO payload")
        self.assertEqual(returned_win[-1], "window-line-163 INFO payload")

        # Without until and without filter, exact --tail <lines> is preserved
        uc, _ = drv_win.fetch_logs("order-service", "feat-log", lines=80)
        self.assertEqual(uc, 200)
        tail_idx = win_cmds[-1].index("--tail")
        self.assertEqual(win_cmds[-1][tail_idx : tail_idx + 2], ["--tail", "80"])
        self.assertNotIn("--until", win_cmds[-1])

        # Regex match and invalid regex 400
        rc, rpay = drv.fetch_logs("order-service", "feat-log", q=r"line-[14]\s+ERROR", regex=True)
        self.assertEqual(rc, 200)
        self.assertEqual(rpay["logs"].splitlines(), ["line-1 ERROR first-needle", "line-4 ERROR second-needle"])
        bad_c, bad_p = drv.fetch_logs("order-service", "feat-log", q="[unclosed", regex=True)
        self.assertEqual(bad_c, 400)
        self.assertIn("invalid regex", bad_p["error"])

        # Invalid since/until and since > until
        self.assertEqual(drv.fetch_logs("order-service", "feat-log", since="bogus")[0], 400)
        self.assertEqual(
            drv.fetch_logs(
                "order-service",
                "feat-log",
                since="2026-12-30T12:00:00Z",
                until="2026-12-30T11:00:00Z",
            )[0],
            400,
        )

        # Context merging & deduplication for overlapping windows
        cc, cpay = drv.fetch_logs("order-service", "feat-log", q="needle", context=1, lines=20)
        self.assertEqual(cc, 200)
        # line-1 (+/-1 -> 0..2), line-4 (+/-1 -> 3..5), line-6 (+/-1 -> 5..7) => 0..7 deduplicated
        self.assertEqual(cpay["line_count"], 8)
        self.assertEqual(len(set(cpay["logs"].splitlines())), 8)

        # Respect max_bytes both smaller (truncation) and larger than 64 KiB
        big_stdout = "\n".join(f"row-{i:04d} " + ("x" * 100) for i in range(900))
        drv_big = DockerRuntimeDriver(
            self.cfg,
            ctx.instances,
            ctx.store,
            runner=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=big_stdout, stderr=""),
        )
        sc_sm, p_sm = drv_big.fetch_logs("order-service", "feat-log", lines=900, max_bytes=1024)
        self.assertEqual(sc_sm, 200)
        self.assertTrue(p_sm["truncated"])
        self.assertLessEqual(len(p_sm["logs"].encode("utf-8")), 1024)

        sc_lg, p_lg = drv_big.fetch_logs("order-service", "feat-log", lines=900, max_bytes=131072)
        self.assertEqual(sc_lg, 200)
        self.assertFalse(p_lg["truncated"])
        self.assertGreater(len(p_lg["logs"].encode("utf-8")), 65536)

    def test_log_sources_file_mode_timezone_continuation_and_traversal_guard(self) -> None:
        log_dir = self.root / "svc-logs"
        log_dir.mkdir()
        outside_file = self.root / "secret.log"
        outside_file.write_text("SECRET_OUTSIDE_CONTENT\n", encoding="utf-8")

        all_log = log_dir / "all.log"
        all_log.write_text(
            "\n".join(
                [
                    "2026-12-30T10:00:00+08:00 INFO early-record",
                    "    early-continuation-line",
                    "2026-12-30T18:00:00+08:00 ERROR target-window-err",
                    "    at com.example.OrderService.create(OrderService.java:88)",
                    "    Caused by: java.lang.IllegalStateException: bad state",
                    "2026-12-30T12:00:00Z INFO after-window-utc",
                    "    late-continuation-line",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        err_log = log_dir / "error.log"
        err_log.write_text("2026-12-30 18:05:00.250 ERROR boom\n", encoding="utf-8")
        rpc_log = log_dir / "rpc.log"
        rpc_log.write_text("2026-12-30 18:06:00.000 INFO rpc-call-ok\n", encoding="utf-8")
        escape_link = log_dir / "escape.log"
        escape_link.symlink_to(outside_file)

        ctx = self._new_ctx()
        self._register_instance(ctx)

        def _inspect_runner(cmd: list[str], **_kw):
            if cmd[:2] == ["docker", "inspect"]:
                mounts = [{"Type": "bind", "Source": str(log_dir), "Destination": "/app/logs"}]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(mounts), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="docker-only-line\n", stderr="")

        drv = DockerRuntimeDriver(self.cfg, ctx.instances, ctx.store, runner=_inspect_runner)

        # Discovery via docker inspect bind mount
        lsc, lsp = drv.list_log_sources("order-service", "feat-log")
        self.assertEqual(lsc, 200)
        self.assertEqual(Path(lsp["log_dir"]), log_dir.resolve())
        names = {item["name"] for item in lsp["sources"]}
        self.assertIn("stdout", names)
        self.assertIn("all.log", names)
        self.assertIn("error.log", names)
        self.assertIn("rpc.log", names)
        self.assertNotIn("escape.log", names)
        all_entry = next(i for i in lsp["sources"] if i["name"] == "all.log")
        self.assertGreater(all_entry["size_bytes"], 0)
        self.assertTrue(all_entry["updated_at"])

        # source="all" reads all.log, applies UTC-normalized time window (+08:00 vs Z), preserves continuation
        ac, ap = drv.fetch_logs(
            "order-service",
            "feat-log",
            source="all",
            since="2026-12-30T09:30:00Z",
            until="2026-12-30T10:30:00Z",
        )
        self.assertEqual(ac, 200)
        self.assertEqual(ap["source"], "all")
        self.assertEqual(ap["source_file"], str(all_log.resolve()))
        self.assertNotEqual(ap["source_file"], "docker-stdout")
        self.assertFalse(ap["fallback"])
        self.assertIn("target-window-err", ap["logs"])
        self.assertIn("Caused by: java.lang.IllegalStateException", ap["logs"])
        self.assertNotIn("early-record", ap["logs"])
        self.assertNotIn("early-continuation-line", ap["logs"])
        self.assertNotIn("after-window-utc", ap["logs"])
        self.assertNotIn("late-continuation-line", ap["logs"])

        # Named source & logical alias via log_files
        ec, ep = drv.fetch_logs("order-service", "feat-log", source="error")
        self.assertEqual(ec, 200)
        self.assertEqual(ep["source_file"], str(err_log.resolve()))
        self.assertIn("boom", ep["logs"])

        lc, lp = drv.fetch_logs("order-service", "feat-log", source="rpc", log_files={"rpc": rpc_log})
        self.assertEqual(lc, 200)
        self.assertEqual(lp["source_file"], str(rpc_log.resolve()))
        self.assertIn("rpc-call-ok", lp["logs"])

        # Missing named source -> 404
        self.assertEqual(drv.fetch_logs("order-service", "feat-log", source="missing-src")[0], 404)

        # Path traversal & escaping symlink -> 400
        for bad_src in ("../secret.log", "sub/app.log", "escape", "escape.log", "..\\secret.log"):
            bc, bp = drv.fetch_logs("order-service", "feat-log", source=bad_src, log_dir=log_dir)
            self.assertEqual(bc, 400, f"expected 400 for {bad_src!r}, got {bc}: {bp}")

        # source="all" fallback when no files exist must report fallback=True & truthful source_file
        drv_nofiles = DockerRuntimeDriver(
            self.cfg,
            ctx.instances,
            ctx.store,
            runner=lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout="[]" if cmd[:2] == ["docker", "inspect"] else "stdout-fallback-line\n",
                stderr="",
            ),
        )
        fc, fp = drv_nofiles.fetch_logs("order-service", "feat-log", source="all")
        self.assertEqual(fc, 200)
        self.assertTrue(fp["fallback"])
        self.assertEqual(fp["requested_source"], "all")
        self.assertEqual(fp["source"], "stdout")
        self.assertEqual(fp["source_file"], "docker-stdout")
        self.assertIn("stdout-fallback-line", fp["logs"])

        # summarize_logs honors since and source
        sc, sp = drv.summarize_logs(
            "order-service",
            "feat-log",
            source="all",
            since="2026-12-30T09:30:00Z",
            until="2026-12-30T10:30:00Z",
        )
        self.assertEqual(sc, 200)
        self.assertEqual(sp["source"], "all")
        self.assertEqual(sp["source_file"], str(all_log.resolve()))
        self.assertEqual(sp["since"], "2026-12-30T09:30:00Z")
        self.assertEqual(sp["error_count"], 2)  # ERROR line + Caused by line

    def test_stream_logs_file_follow_and_docker_subprocess_cleanup(self) -> None:
        log_file = self.root / "stream.log"
        log_file.write_text("INFO initial-line Bearer secret-tok-abc123\n", encoding="utf-8")

        ctx = self._new_ctx()
        self._register_instance(ctx, log_file=str(log_file))
        drv_file = DockerRuntimeDriver(self.cfg, ctx.instances, ctx.store)

        events: list[dict] = []

        def _append_later() -> None:
            threading.Event().wait(0.08)
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write("INFO appended-needle\n")
                fh.flush()

        th = threading.Thread(target=_append_later, daemon=True)
        th.start()
        for ev in drv_file.stream_logs(
            "order-service",
            "feat-log",
            max_wait=0.45,
            heartbeat_interval=0.12,
            poll_interval=0.03,
        ):
            events.append(ev)
        th.join(timeout=1.0)
        self.assertTrue(any(e["event"] == "log" and "Bearer ***" in e["line"] and "secret-tok-abc123" not in e["line"] for e in events))
        self.assertTrue(any(e["event"] == "log" and "appended-needle" in e["line"] for e in events))
        self.assertTrue(any(e["event"] == "heartbeat" for e in events))
        self.assertEqual(events[-1]["event"], "done")

        # Eager validation error before iteration begins
        with self.assertRaises(LogStreamError) as ctx_err:
            drv_file.stream_logs("order-service", "feat-log", q="[bad", regex=True)
        self.assertEqual(ctx_err.exception.status_code, 400)

        # Docker follow mode with real Python child process verifies cleanup on early close
        ctx2 = self._new_ctx()
        self._register_instance(ctx2)
        spawned: list[subprocess.Popen] = []
        popen_cmds: list[list[str]] = []

        def _fake_popen(cmd, **kwargs):
            popen_cmds.append(list(cmd))
            script = (
                "import sys, time\n"
                "print('INFO first-stream Bearer live-token-9999', flush=True)\n"
                "print('INFO second-stream', flush=True)\n"
                "time.sleep(30)\n"
            )
            p = subprocess.Popen([sys.executable, "-u", "-c", script], **kwargs)
            spawned.append(p)
            return p

        drv_docker = DockerRuntimeDriver(self.cfg, ctx2.instances, ctx2.store, popen_runner=_fake_popen)
        it = drv_docker.stream_logs(
            "order-service",
            "feat-log",
            lines=50,
            max_wait=10.0,
            heartbeat_interval=0.2,
            poll_interval=0.05,
        )
        first = next(it)
        self.assertEqual(first["event"], "log")
        self.assertIn("Bearer ***", first["line"])
        self.assertNotIn("live-token-9999", first["line"])
        it.close()
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "child stream process must be terminated and reaped on close")
        self.assertIn("--tail", popen_cmds[-1])
        self.assertEqual(popen_cmds[-1][popen_cmds[-1].index("--tail") + 1], "50")

        # Docker follow mode omits --tail when until is specified
        it_until = drv_docker.stream_logs(
            "order-service",
            "feat-log",
            lines=50,
            until="2026-12-30T12:00:00+08:00",
            max_wait=10.0,
            heartbeat_interval=0.2,
            poll_interval=0.05,
        )
        next(it_until)
        it_until.close()
        self.assertNotIn("--tail", popen_cmds[-1])
        self.assertEqual(popen_cmds[-1][popen_cmds[-1].index("--until") + 1], "2026-12-30T12:00:00+08:00")
        self.assertIsNotNone(spawned[-1].poll())

    def test_smoke_probe_headers_prometheus_and_verify_log(self) -> None:
        # 1. Unit checks for Prometheus parser & URI matcher
        prom_sample = (
            'http_server_requests_seconds_count{exception="None",method="GET",outcome="SUCCESS",'
            'status="200",uri="/api/orders/{id}",} 4\n'
            'http_server_requests_seconds_count{method="GET",status="200",uri="/actuator/health"} 12\n'
        )
        entries = parse_prometheus_http_samples(prom_sample)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["uri"], "/api/orders/{id}")
        self.assertEqual(match_prometheus_uri("/api/orders/123", "/api/orders/123?expand=1"), 3)
        self.assertEqual(match_prometheus_uri("/api/orders/{id}", "/api/orders/98765?expand=true"), 2)
        self.assertEqual(match_prometheus_uri("/orders/{id}", "/svc/orders/98765"), 1)
        self.assertEqual(match_prometheus_uri("UNKNOWN", "/api/orders/123"), 0)

        before = {"entries": parse_prometheus_http_samples('http_server_requests_seconds_count{method="GET",uri="/api/orders/{id}",status="200"} 3\n')}
        after = {"entries": parse_prometheus_http_samples('http_server_requests_seconds_count{method="GET",uri="/api/orders/{id}",status="200"} 4\n')}
        delta = compute_prometheus_http_delta(before, after, method="GET", path="/api/orders/99?x=1", status=200)
        self.assertTrue(delta["metrics_matched"])
        self.assertEqual(delta["metrics_delta"], 1)
        self.assertEqual(len(delta["metrics_sample"]), 1)

        # Cold-start series absent in before, appearing in after
        cold = compute_prometheus_http_delta(
            {"entries": []},
            {"entries": parse_prometheus_http_samples('http_server_requests_seconds_count{method="POST",uri="/api/orders",status="201"} 1\n')},
            method="POST",
            path="/api/orders",
            status=201,
        )
        self.assertTrue(cold["metrics_matched"])
        self.assertEqual(cold["metrics_delta"], 1)

        # No increment
        flat = compute_prometheus_http_delta(before, before, method="GET", path="/api/orders/99", status=200)
        self.assertFalse(flat["metrics_matched"])
        self.assertEqual(flat["metrics_delta"], 0)

        # Unreachable/HTML safe degradation
        self.assertIsNone(snapshot_prometheus_http_count("http://127.0.0.1:1/actuator/prometheus", timeout=0.3))
        self.assertEqual(compute_prometheus_http_delta(None, after, method="GET", path="/a", status=200)["metrics_matched"], None)

        # 2. verify_smoke_log empty trace_id guard + retry logic + multi-source lookup
        fetch_calls: list[dict] = []

        class _StubRuntime:
            def list_log_sources(self, service, tag, log_dir=None, log_files=None):
                return 200, {
                    "sources": [
                        {"name": "stdout", "kind": "stdout"},
                        {"name": "all.log", "kind": "file"},
                    ]
                }

            def fetch_logs(self, service, tag, **kw):
                fetch_calls.append(dict(kw))
                if kw.get("source") == "all" and len([c for c in fetch_calls if c.get("source") == "all"]) >= 3:
                    return 200, {"source": "all", "source_file": "/app/logs/all.log", "logs": f"INFO trace={kw['q']} ok"}
                return 200, {"source": kw.get("source"), "source_file": "docker-stdout", "logs": ""}

        stub = _StubRuntime()
        for empty_tid in ("", "   "):
            res_empty = verify_smoke_log(stub, "order-service", "feat-a", empty_tid, retry_delay=0)
            self.assertFalse(res_empty["matched"])
            self.assertEqual(res_empty["attempts"], 0)
        self.assertEqual(fetch_calls, [])

        sleeps: list[float] = []
        res_retry = verify_smoke_log(
            stub,
            "order-service",
            "feat-a",
            "tr-retry-7",
            retries=3,
            retry_delay=0,
            sleep_fn=sleeps.append,
        )
        self.assertTrue(res_retry["matched"])
        self.assertEqual(res_retry["attempts"], 3)
        self.assertEqual(res_retry["source"], "all")
        self.assertEqual(res_retry["source_file"], "/app/logs/all.log")
        self.assertTrue(all(c["lines"] == 120 and c["since"] == "2m" for c in fetch_calls))
        self.assertEqual(sleeps, [])

        # summarize_smoke_verification matrix
        self.assertEqual(summarize_smoke_verification(True, True), (True, "log+metrics"))
        self.assertEqual(summarize_smoke_verification(True, False), (True, "log"))
        self.assertEqual(summarize_smoke_verification(True, None), (True, "log"))
        self.assertEqual(summarize_smoke_verification(False, True), (True, "metrics"))
        self.assertEqual(summarize_smoke_verification(False, False), (False, "none"))
        self.assertEqual(summarize_smoke_verification(False, None), (False, "none"))

        # 3. run_smoke_probe response_headers filtering & live Prometheus delta
        state = {"hits": 0, "html": False, "status": 200}

        class _BackendStub(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/actuator/prometheus":
                    if state["html"]:
                        raw = b"<html>not metrics</html>"
                        self.send_response(state["status"])
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    body = (
                        f'http_server_requests_seconds_count{{method="GET",uri="/api/orders/{{id}}",status="200"}} {state["hits"]}\n'
                    ).encode("utf-8")
                    self.send_response(state["status"])
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/api/orders/"):
                    state["hits"] += 1
                    raw = json.dumps({"ok": True, "traceId": "tr-live-1"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Route-Tag", "feat-smoke")
                    self.send_header("X-Trace-Id", "tr-live-1")
                    self.send_header("Set-Cookie", "sid=super-secret")
                    self.send_header("Authorization", "Bearer top-secret")
                    self.send_header("X-Auth-Token", "tok-secret")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        srv = _Srv(("127.0.0.1", 0), _BackendStub)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            code, pay = run_smoke_probe(
                ingress_base=f"http://127.0.0.1:{port}",
                base_domain="lane.example.test",
                tag="feat-smoke",
                path="/api/orders/42?expand=true",
                metrics_url=f"http://127.0.0.1:{port}/actuator/prometheus",
            )
            self.assertEqual(code, 200)
            rh = pay["response_headers"]
            self.assertEqual(rh.get("x-route-tag"), "feat-smoke")
            self.assertEqual(rh.get("x-trace-id"), "tr-live-1")
            self.assertNotIn("set-cookie", rh)
            self.assertNotIn("authorization", rh)
            self.assertNotIn("x-auth-token", rh)
            self.assertTrue(pay["metrics_matched"])
            self.assertEqual(pay["metrics_delta"], 1)
            self.assertEqual(len(pay["metrics_sample"]), 1)

            # HTML / 500 metrics endpoint degrades cleanly to None
            state["html"] = True
            code_h, pay_h = run_smoke_probe(
                ingress_base=f"http://127.0.0.1:{port}",
                base_domain="lane.example.test",
                tag="feat-smoke",
                path="/api/orders/43",
                metrics_url=f"http://127.0.0.1:{port}/actuator/prometheus",
            )
            self.assertEqual(code_h, 200)
            self.assertIsNone(pay_h["metrics_matched"])
            self.assertIsNone(pay_h["metrics_delta"])

            state["html"] = False
            state["status"] = 500
            code_5, pay_5 = run_smoke_probe(
                ingress_base=f"http://127.0.0.1:{port}",
                base_domain="lane.example.test",
                tag="feat-smoke",
                path="/api/orders/44",
                metrics_url=f"http://127.0.0.1:{port}/actuator/prometheus",
            )
            self.assertEqual(code_5, 200)
            self.assertIsNone(pay_5["metrics_matched"])
            self.assertIsNone(pay_5["metrics_delta"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_api_logs_sources_summary_stream_and_smoke_matrix(self) -> None:
        log_dir = self.root / "http-logs"
        log_dir.mkdir()
        all_log = log_dir / "all.log"
        now_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        all_log.write_text(f"{now_ts} INFO startup-ok\n{now_ts} ERROR http-err-1\n", encoding="utf-8")

        prom_state = {"inc": True, "count": 0, "emit_trace": True}

        class _IngressAndMetrics(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/actuator/prometheus":
                    body = (
                        f'http_server_requests_seconds_count{{method="GET",uri="/api/ping",status="200"}} {prom_state["count"]}\n'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/ping":
                    if prom_state["inc"]:
                        prom_state["count"] += 1
                    tid = "tr-http-99" if prom_state["emit_trace"] else ""
                    if tid:
                        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        with all_log.open("a", encoding="utf-8") as fh:
                            fh.write(f"{ts} INFO trace={tid} ping\n")
                    raw = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Route-Tag", "feat-http")
                    self.send_header("Set-Cookie", "session=hide-me")
                    if tid:
                        self.send_header("X-Trace-Id", tid)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        stub_srv = _Srv(("127.0.0.1", 0), _IngressAndMetrics)
        stub_port = stub_srv.server_address[1]
        threading.Thread(target=stub_srv.serve_forever, daemon=True).start()

        ctx = self._new_ctx()
        ctx.cfg = replace(ctx.cfg, project=replace(ctx.cfg.project, smoke_ingress_base=f"http://127.0.0.1:{stub_port}"))
        self._register_instance(
            ctx,
            service="order-service",
            tag="feat-http",
            http_port=stub_port,
            log_dir=str(log_dir),
        )
        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        tok = "v2-admin-tok"
        hdrs = {"Authorization": f"Bearer {tok}"}

        try:
            with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": tok}, clear=False):
                # /sources
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/logs/order-service/feat-http/sources", headers=hdrs),
                    timeout=5,
                ) as r_src:
                    src_pay = json.loads(r_src.read().decode("utf-8"))
                self.assertIn("all.log", {s["name"] for s in src_pay["sources"]})

                # Invalid regex -> 400 JSON on both query and stream endpoints
                for ep in (
                    f"{base}/api/v1/logs/order-service/feat-http?regex=1&q=%5Bbad",
                    f"{base}/api/v1/logs/order-service/feat-http/stream?regex=1&q=%5Bbad&max_wait=1",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        urllib.request.urlopen(urllib.request.Request(ep, headers=hdrs), timeout=5)
                    self.assertEqual(cm.exception.code, 400)

                # /summary honors source=all & since=5m
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/logs/order-service/feat-http/summary?source=all&since=5m", headers=hdrs),
                    timeout=5,
                ) as r_sum:
                    sum_pay = json.loads(r_sum.read().decode("utf-8"))
                self.assertEqual(sum_pay["source"], "all")
                self.assertEqual(sum_pay["source_file"], str(all_log.resolve()))
                self.assertEqual(sum_pay["error_count"], 1)

                # /stream supports source=all and returns SSE
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/logs/order-service/feat-http/stream?source=all&max_wait=0.35", headers=hdrs),
                    timeout=5,
                ) as r_st:
                    self.assertIn("text/event-stream", r_st.headers.get("Content-Type", ""))
                    sse_txt = r_st.read().decode("utf-8")
                self.assertIn("startup-ok", sse_txt)
                self.assertIn("event: done", sse_txt)

                def _smoke_post(**extra):
                    req = urllib.request.Request(
                        f"{base}/api/v1/smoke",
                        data=json.dumps(
                            {
                                "tag": "feat-http",
                                "path": "/api/ping",
                                "verify_service": "order-service",
                                "verify_log_delay": 0,
                                **extra,
                            }
                        ).encode("utf-8"),
                        headers={**hdrs, "Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return json.loads(r.read().decode("utf-8"))

                # 1. log+metrics
                prom_state.update(inc=True, emit_trace=True)
                p1 = _smoke_post()
                self.assertTrue(p1["route_verified"])
                self.assertEqual(p1["verification_method"], "log+metrics")
                self.assertTrue(p1["log_matched"])
                self.assertTrue(p1["metrics_matched"])
                self.assertEqual(p1["metrics_delta"], 1)
                self.assertEqual(p1["response_headers"].get("x-route-tag"), "feat-http")
                self.assertNotIn("set-cookie", p1["response_headers"])

                # 2. log only (verify_metrics=False)
                prom_state.update(inc=False, emit_trace=True)
                p2 = _smoke_post(verify_metrics=False)
                self.assertTrue(p2["route_verified"])
                self.assertEqual(p2["verification_method"], "log")
                self.assertTrue(p2["log_matched"])
                self.assertIsNone(p2["metrics_matched"])

                # 3. metrics only (empty trace_id)
                prom_state.update(inc=True, emit_trace=False)
                p3 = _smoke_post()
                self.assertTrue(p3["route_verified"])
                self.assertEqual(p3["verification_method"], "metrics")
                self.assertFalse(p3["log_matched"])
                self.assertTrue(p3["metrics_matched"])

                # 4. none (no trace_id, no metric increment)
                prom_state.update(inc=False, emit_trace=False)
                p4 = _smoke_post()
                self.assertFalse(p4["route_verified"])
                self.assertEqual(p4["verification_method"], "none")
                self.assertFalse(p4["log_matched"])
                self.assertFalse(p4["metrics_matched"])

                # Invalid metrics_path rejected with 400
                with self.assertRaises(urllib.error.HTTPError) as cm_mp:
                    _smoke_post(metrics_path="http://evil.example.test/metrics")
                self.assertEqual(cm_mp.exception.code, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()
            stub_srv.shutdown()
            stub_srv.server_close()
