from __future__ import annotations

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import http.server
import json
import os
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import load_config
from lanebox.core.deploy_pipeline import DeployPipeline
from lanebox.core.deploy_worker import DeployWorker
from lanebox.core import deploy_worker as deploy_worker_module
from lanebox.core.monitor import LaneMonitor
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.core.scheduler import NodeScheduler

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _ConfigUpstreamHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        body = {
            "name": "order-service",
            "profiles": ["test"],
            "propertySources": [
                {
                    "name": "config-repo",
                    "source": {
                        "xxl.job.admin.addresses": "http://127.0.0.1:8098",
                        "xxl.job.accessToken": "secret-xxl-tok-999",
                        "app.flag": "on",
                    },
                }
            ],
        }
        raw = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _AuthCheckXxlHandler(http.server.BaseHTTPRequestHandler):
    seen_tokens: list[str] = []

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        tok = self.headers.get("XXL-JOB-ACCESS-TOKEN", "")
        self.__class__.seen_tokens.append(f"{self.path}:{tok}")
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        ok = tok == "secret-xxl-tok-999"
        resp = {"code": 200 if ok else 500, "msg": "ok" if ok else "invalid access token"}
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class M5ProductionLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m5-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init_git_repo(self, repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "config", "user.email", "ci@example.test"],
            ["git", "config", "user.name", "CI Bot"],
        ):
            subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "README.md").write_text("base\n", encoding="utf-8")
        (repo_dir / "pom.xml").write_text("<project/>", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)

        subprocess.run(["git", "checkout", "-b", "feat/sql-billing"], cwd=str(repo_dir), check=True, capture_output=True)
        mig = repo_dir / "db" / "migration"
        mig.mkdir(parents=True)
        (mig / "V2__billing.sql").write_text("ALTER TABLE t ADD COLUMN c INT;\n", encoding="utf-8")
        (repo_dir / "package.json").write_text('{"name":"fe"}', encoding="utf-8")
        (repo_dir / "dist").mkdir()
        (repo_dir / "dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "feat sql"], cwd=str(repo_dir), check=True, capture_output=True)

    def test_deploy_worker_git_to_container_and_teardown(self) -> None:
        repo_dir = self.root / "upstream-repo"
        self._init_git_repo(repo_dir)

        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        cfg = replace(
            cfg,
            backend_services={
                "order-service": replace(cfg.backend_services["order-service"], repo_url=str(repo_dir)),
            },
            frontend_services={
                "web-console": replace(
                    cfg.frontend_services["web-console"],
                    repo_url=str(repo_dir),
                    frontend_versions_root=str(self.root / "nginx" / "front" / "versions"),
                ),
            },
        )
        data_dir = self.root / "data"
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", data_dir)
        docker_cmds: list[list[str]] = []

        def _fake_cmd(cmd: list[str], **kw):
            if cmd[0] == "git":
                return subprocess.run(cmd, **kw)
            if cmd[0] == "mvn":
                ws = Path(kw["cwd"])
                jar_dir = ws / "order-app" / "target"
                jar_dir.mkdir(parents=True, exist_ok=True)
                (jar_dir / "order-app.jar").write_bytes(b"fake-fat-jar-bytes")
                return SimpleNamespace(returncode=0, stdout="BUILD SUCCESS", stderr="")
            if cmd[0] == "pnpm":
                return SimpleNamespace(returncode=0, stdout="DONE dist", stderr="")
            docker_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store, runner=_fake_cmd)
        scheduler = NodeScheduler(cfg)
        worker = DeployWorker(
            cfg,
            ctx.store,
            ctx.instances,
            runtime,
            scheduler,
            workspace_root=self.root / "ws",
            control_port=18099,
            cmd_runner=_fake_cmd,
            health_timeout=0,
        )
        pipe = DeployPipeline(cfg, ctx.store, worker_fn=worker.execute)

        # Protected branch rejected by default
        c_bad, r_bad = pipe.submit(kind="backend", service="order-service", branch="main", operator="alice", run_async=False)
        self.assertEqual(c_bad, 400)
        self.assertIn("protected branch", r_bad["error"])

        # Queued job cancellation works when worker isn't invoked inline
        no_worker_pipe = DeployPipeline(cfg, ctx.store, worker_fn=None)
        cq, rq = no_worker_pipe.submit(kind="backend", service="order-service", branch="feat/sql-billing", operator="alice")
        self.assertEqual(cq, 202)
        cc, rc = no_worker_pipe.cancel_job(rq["job"]["job_id"], operator="alice")
        self.assertEqual(cc, 200)
        self.assertEqual(rc["job"]["status"], "cancelled")

        # Full backend deploy through local git + mocked mvn + mocked docker run
        c_be, r_be = pipe.submit(
            kind="backend",
            service="order-service",
            branch="feat/sql-billing",
            tag="",
            operator="alice",
            run_async=False,
        )
        self.assertEqual(c_be, 202)
        self.assertEqual(r_be["job"]["status"], "succeeded")
        inst_doc = ctx.instances.read()
        be_meta = inst_doc["backend"]["order-service:feat-sql-billing"]
        self.assertEqual(be_meta["sql_changes"], ["db/migration/V2__billing.sql"])
        self.assertEqual(be_meta["http_port"], 18100)
        self.assertTrue(any(cmd[0:2] == ["docker", "run"] and "lanebox-order-service-feat-sql-billing" in cmd for cmd in docker_cmds))

        # Full frontend deploy
        c_fe, r_fe = pipe.submit(
            kind="frontend",
            service="web-console",
            branch="feat/sql-billing",
            operator="alice",
            run_async=False,
        )
        self.assertEqual(c_fe, 202)
        self.assertEqual(r_fe["job"]["status"], "succeeded")
        fe_meta = ctx.instances.read()["frontend"]["feat-sql-billing"]
        self.assertIn("deployed_commit_sha", fe_meta)
        self.assertRegex(fe_meta["deployed_commit_sha"], r"^[0-9a-f]{40}$")
        expected_dist = self.root / "nginx" / "front" / "versions" / "feat-sql-billing"
        self.assertEqual(Path(fe_meta["dist_path"]), expected_dist.resolve())
        self.assertTrue((expected_dist / "index.html").is_file())

        # Baseline deployment requires an explicit trusted internal opt-in.
        c_baseline_denied, _ = pipe.submit(
            kind="frontend", service="web-console", branch="feat/sql-billing",
            tag="baseline", operator="alice", run_async=False,
        )
        self.assertEqual(c_baseline_denied, 400)
        c_backend_baseline, _ = pipe.submit(
            kind="backend", service="order-service", branch="feat/sql-billing",
            tag="baseline", operator="alice", allow_baseline=True, run_async=False,
        )
        self.assertEqual(c_backend_baseline, 400)
        c_baseline, r_baseline = pipe.submit(
            kind="frontend", service="web-console", branch="feat/sql-billing",
            tag="baseline", operator="internal-plugin", allow_baseline=True, run_async=False,
        )
        self.assertEqual(c_baseline, 202)
        self.assertEqual(r_baseline["job"]["status"], "succeeded")
        baseline_dist = self.root / "nginx" / "front" / "versions" / "baseline"
        self.assertEqual((baseline_dist / "index.html").read_text(encoding="utf-8"), "<html>ok</html>")
        real_copytree = deploy_worker_module.shutil.copytree
        def _partial_publish(source, target, *args, **kwargs):
            Path(target).mkdir(parents=True)
            (Path(target) / "partial").write_text("partial", encoding="utf-8")
            raise OSError("injected publish failure")
        with patch.object(deploy_worker_module.shutil, "copytree", side_effect=_partial_publish):
            _, publish_failed = pipe.submit(
                kind="frontend", service="web-console", branch="feat/sql-billing",
                tag="baseline", operator="internal-plugin", allow_baseline=True, run_async=False,
            )
        self.assertEqual(publish_failed["job"]["status"], "failed")
        self.assertEqual((baseline_dist / "index.html").read_text(encoding="utf-8"), "<html>ok</html>")
        self.assertFalse(list(baseline_dist.parent.glob(".baseline.*.stage")))
        old_baseline_meta = ctx.instances.read()["frontend"]["baseline"]
        update_instances = ctx.instances.update
        def _fail_baseline_metadata(mutator):
            if ctx.instances.read()["frontend"].get("baseline", {}).get("deployment_id") == old_baseline_meta["deployment_id"]:
                raise OSError("injected metadata write failure")
            return update_instances(mutator)
        ctx.instances.update = _fail_baseline_metadata
        _, failed_baseline = pipe.submit(
            kind="frontend", service="web-console", branch="feat/sql-billing",
            tag="baseline", operator="internal-plugin", allow_baseline=True, run_async=False,
        )
        self.assertEqual(failed_baseline["job"]["status"], "failed")
        self.assertEqual(ctx.instances.read()["frontend"]["baseline"], old_baseline_meta)
        self.assertEqual((baseline_dist / "index.html").read_text(encoding="utf-8"), "<html>ok</html>")
        ctx.instances.update = update_instances
        _, retried_baseline = pipe.submit(
            kind="frontend", service="web-console", branch="feat/sql-billing",
            tag="baseline", operator="internal-plugin", allow_baseline=True, run_async=False,
        )
        self.assertEqual(retried_baseline["job"]["status"], "succeeded")

        # Re-deploying the same service/tag must replace the built identity and clear old merge markers.
        first_deployment_sha = fe_meta["deployed_commit_sha"]
        ctx.instances.update(lambda d: d["frontend"]["feat-sql-billing"].update(
            merged_detected_at="2026-12-14T10:00:00+00:00",
            merged_detected_deployment_id=f"web-console:feat-sql-billing:{first_deployment_sha}:old"))
        (repo_dir / "dist" / "index.html").write_text("<html>second build</html>", encoding="utf-8")
        subprocess.run(["git", "add", "dist/index.html"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "second frontend build"], cwd=str(repo_dir), check=True, capture_output=True)
        c_fe2, r_fe2 = pipe.submit(
            kind="frontend", service="web-console", branch="feat/sql-billing", operator="alice", run_async=False,
        )
        self.assertEqual(c_fe2, 202)
        self.assertEqual(r_fe2["job"]["status"], "succeeded")
        fe_meta2 = ctx.instances.read()["frontend"]["feat-sql-billing"]
        self.assertNotEqual(fe_meta2["deployed_commit_sha"], first_deployment_sha)
        self.assertEqual(fe_meta2["commit"], fe_meta2["deployed_commit_sha"][:7])
        self.assertEqual(fe_meta2["deployment_id"], r_fe2["job"]["job_id"])
        self.assertEqual(Path(fe_meta2["worktree_dir"]),
                         (self.root / "ws" / "worktrees" / "web-console" / "feat-sql-billing").resolve())
        self.assertNotIn("merged_detected_at", fe_meta2)
        self.assertIn("second build", (expected_dist / "index.html").read_text(encoding="utf-8"))

        # Concurrent same-tag jobs must not mutate one another's worktree or static output.
        active_builds = 0
        max_active_builds = 0
        active_lock = threading.Lock()

        def _slow_cmd(cmd: list[str], **kw):
            nonlocal active_builds, max_active_builds
            if cmd[0] == "pnpm":
                with active_lock:
                    active_builds += 1
                    max_active_builds = max(max_active_builds, active_builds)
                time.sleep(0.05)
                with active_lock:
                    active_builds -= 1
                return SimpleNamespace(returncode=0, stdout="DONE dist", stderr="")
            return _fake_cmd(cmd, **kw)

        worker._cmd_runner = _slow_cmd
        def _submit_concurrent(_: int):
            return pipe.submit(kind="frontend", service="web-console", branch="feat/sql-billing",
                               operator="alice", run_async=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent_results = list(pool.map(_submit_concurrent, (1, 2)))
        self.assertTrue(all(status == 202 and result["job"]["status"] == "succeeded"
                            for status, result in concurrent_results))
        self.assertEqual(max_active_builds, 1)
        current_fe = ctx.instances.read()["frontend"]["feat-sql-billing"]
        worktree_head = subprocess.check_output(
            ["git", "-C", current_fe["worktree_dir"], "rev-parse", "HEAD"], text=True,
        ).strip()
        self.assertEqual(current_fe["deployed_commit_sha"], worktree_head)
        self.assertIn("second build", (expected_dist / "index.html").read_text(encoding="utf-8"))

        # Full lane teardown cleans docker + instances + worktrees + xxl cache
        ctx.store.upsert_xxl_executor("order-service", "feat-sql-billing", "127.0.0.1", 9999, "order-service")
        c_td, r_td = runtime.teardown_lane("feat-sql-billing", operator="alice", work_dir=self.root / "ws")
        self.assertEqual(c_td, 200)
        self.assertEqual(r_td["removed_services"], ["order-service"])
        self.assertTrue(r_td["removed_frontend"])
        self.assertIsNone(ctx.store.get_xxl_executor("order-service", "feat-sql-billing"))
        self.assertEqual(ctx.instances.read()["backend"], {})
        self.assertEqual(set(ctx.instances.read()["frontend"]), {"baseline"})

    def test_monitor_health_sync_ttl_warning_and_reaper(self) -> None:
        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        data_dir = self.root / "mon-data"
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", data_dir)
        now = datetime.now(timezone.utc)
        soon = (now + timedelta(hours=2)).isoformat(timespec="seconds")
        expired = (now - timedelta(minutes=10)).isoformat(timespec="seconds")

        ctx.instances.update(
            lambda d: d["backend"].update(
                {
                    "order-service:feat-oom": {
                        "service": "order-service",
                        "tag": "feat-oom",
                        "node_id": "node-1",
                        "container_status": "Up 5m",
                        "expires_at": soon,
                    },
                    "auth-service:feat-exp": {
                        "service": "auth-service",
                        "tag": "feat-exp",
                        "node_id": "node-1",
                        "container_status": "Up 3d",
                        "expires_at": expired,
                    },
                }
            )
        )

        def _mon_runner(cmd: list[str], **_kw):
            if "inspect" in cmd:
                return SimpleNamespace(returncode=0, stdout="exited|true|137", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store, runner=_mon_runner)
        scheduler = NodeScheduler(cfg)
        events: list[dict] = []

        class _Notifier:
            def is_configured(self) -> bool:
                return True

            def send_event(self, **kw):
                events.append(kw)
                return {"ok": True, "sent": True}

        mon = LaneMonitor(cfg, ctx.store, ctx.instances, runtime, scheduler, notifiers=[_Notifier()])
        res = mon.run_once(auto_reap=True, now=now)
        self.assertIn("order-service:feat-oom", res["abnormal"])
        self.assertIn("order-service:feat-oom", res["ttl_warned"])
        self.assertIn("auth-service:feat-exp", res["reaped"])
        doc = ctx.instances.read()
        self.assertNotIn("auth-service:feat-exp", doc["backend"])
        self.assertIn("OOMKilled", doc["backend"]["order-service:feat-oom"]["container_status"])
        ev_types = {e["event"] for e in events}
        self.assertIn("container_abnormal", ev_types)
        self.assertIn("ttl_expiring", ev_types)

    def test_config_proxy_token_caching_nodes_and_tokens_api_and_cli(self) -> None:
        up_srv = _Srv(("127.0.0.1", 0), _ConfigUpstreamHandler)
        xxl_srv = _Srv(("127.0.0.1", 0), _AuthCheckXxlHandler)
        threading.Thread(target=up_srv.serve_forever, daemon=True).start()
        threading.Thread(target=xxl_srv.serve_forever, daemon=True).start()
        up_port = up_srv.server_address[1]
        xxl_port = xxl_srv.server_address[1]
        _AuthCheckXxlHandler.seen_tokens = []

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "api-data")
        ctx.cfg.adapters["config_proxy"]["upstream_url"] = f"http://127.0.0.1:{up_port}"
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-cfg",
                {
                    "service": "order-service",
                    "tag": "feat-cfg",
                    "node_id": "node-1",
                    "xxl_host": "127.0.0.1",
                    "xxl_port": xxl_port,
                    "container_status": "Up 2m",
                    "expires_at": "2099-01-01T00:00:00+00:00",
                },
            )
        )
        # Prevent real clone attempts if test submits a deploy without wait
        assert ctx.pipeline is not None
        ctx.pipeline._worker_fn = None

        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        api_port = httpd.server_address[1]
        assert ctx.config_proxy is not None
        ctx.config_proxy.control_port = api_port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{api_port}"

        try:
            # 1. Config proxy rewrites propertySources & caches XXL accessToken without exposing it
            with urllib.request.urlopen(f"{base}/internal/config-proxy/order-service/feat-cfg/order-service/test", timeout=5) as resp:
                rewritten = json.loads(resp.read().decode("utf-8"))
            kv = rewritten["propertySources"][0]["source"]
            self.assertEqual(kv["xxl.job.admin.addresses"], f"http://127.0.0.1:{api_port}/internal/xxl-proxy/order-service/feat-cfg")

            # Reject forwarded requests with 403
            req_xff = urllib.request.Request(
                f"{base}/internal/config-proxy/order-service/feat-cfg/order-service/test",
                headers={"X-Forwarded-For": "10.0.0.5"},
            )
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req_xff, timeout=5)
            self.assertEqual(cm.exception.code, 403)

            # 2. XXL trigger forwards cached XXL-JOB-ACCESS-TOKEN header & handler list never leaks it
            tok = "m5-admin-tok"
            with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": tok, "LANEBOX_URL": base, "LANEBOX_TOKEN": tok}, clear=False):
                req_h = urllib.request.Request(
                    f"{base}/api/v1/xxl/order-service/feat-cfg/handlers",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                h_raw = urllib.request.urlopen(req_h, timeout=5).read().decode("utf-8")
                self.assertNotIn("secret-xxl-tok-999", h_raw)
                self.assertTrue(json.loads(h_raw)["executor"]["online"])

                req_tr = urllib.request.Request(
                    f"{base}/api/v1/xxl/order-service/feat-cfg/trigger",
                    data=json.dumps({"handler": "demoJob"}).encode("utf-8"),
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_tr, timeout=5) as tr_r:
                    self.assertEqual(tr_r.status, 200)
                self.assertIn("/run:secret-xxl-tok-999", _AuthCheckXxlHandler.seen_tokens)

                # 3. CLI nodes, tokens, deploy, teardown
                self.assertEqual(lanectl.main(["nodes", "--json"]), 0)
                self.assertEqual(lanectl.main(["tokens", "--action", "issue", "--operator", "bob", "--label", "dev", "--json"]), 0)
                self.assertEqual(lanectl.main(["tokens", "--action", "list", "--json"]), 0)
                tok_list = ctx.store.list_personal_tokens()
                self.assertEqual(len(tok_list), 1)
                self.assertEqual(
                    lanectl.main(["tokens", "--action", "revoke", "--token-id", tok_list[0]["token_id"], "--json"]),
                    0,
                )
                self.assertTrue(ctx.store.list_personal_tokens()[0]["revoked_at"])
                self.assertEqual(lanectl.main(["deploy", "--service", "order-service", "--branch", "feat/cli", "--json"]), 0)
                with patch.object(ctx.runtime, "run_on_node", return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")):
                    self.assertEqual(lanectl.main(["teardown", "--tag", "feat-cfg", "--json"]), 0)
                self.assertNotIn("order-service:feat-cfg", ctx.instances.read()["backend"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            up_srv.shutdown()
            up_srv.server_close()
            xxl_srv.shutdown()
            xxl_srv.server_close()
