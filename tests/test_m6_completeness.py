from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import build_context
from lanebox.config import ClusterNodeConfig, load_config, validate_config_dict
from lanebox.core.deploy_pipeline import DeployPipeline
from lanebox.core.deploy_worker import DeployWorker
from lanebox.core.git_inspector import count_commits_behind, is_commit_merged_into_base
from lanebox.core.monitor import LaneMonitor
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.core.scheduler import NodeScheduler
from lanebox.plugins.builders.custom_shell import CustomShellBuildRunner

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _load_module(name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class M6CompletenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m6-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git_env(self) -> dict[str, str]:
        return {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test Bot",
            "GIT_AUTHOR_EMAIL": "bot@example.test",
            "GIT_COMMITTER_NAME": "Test Bot",
            "GIT_COMMITTER_EMAIL": "bot@example.test",
        }

    def test_config_v3_fields_and_validation(self) -> None:
        cfg = validate_config_dict(
            {
                "project": {"name": "v3-app", "base_domain": "v3.example.test"},
                "security": {
                    "auth_mode": "local_token",
                    "trusted_internal_cidrs": ["127.0.0.1/32", "10.8.0.0/16"],
                },
                "cluster": {"auto_teardown_merged": True},
                "services": {
                    "backend": {
                        "go-svc": {
                            "repo_url": "https://github.com/example-org/go-svc.git",
                            "builder": "custom_shell",
                            "build_args": "go build -o dist/go-svc .",
                            "container_port": 9090,
                            "docker_image": "alpine:3.20",
                            "network_mode": "host",
                            "env": {"APP_MODE": "lane"},
                        }
                    }
                },
            }
        )
        self.assertTrue(cfg.cluster.auto_teardown_merged)
        self.assertEqual(cfg.security.trusted_internal_cidrs, ("127.0.0.1/32", "10.8.0.0/16"))
        svc = cfg.backend_services["go-svc"]
        self.assertEqual(svc.builder, "custom_shell")
        self.assertEqual(svc.container_port, 9090)
        self.assertEqual(svc.docker_image, "alpine:3.20")
        self.assertEqual(svc.network_mode, "host")
        self.assertEqual(dict(svc.env), {"APP_MODE": "lane"})

        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "v3.example.test"},
                    "security": {"trusted_internal_cidrs": ["not-a-cidr"]},
                }
            )
        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "v3.example.test"},
                    "services": {
                        "backend": {"bad-net": {"network_mode": "macvlan"}}
                    },
                }
            )

    def test_custom_shell_builder_remote_ssh_and_network_modes(self) -> None:
        # 1. Direct CustomShellBuildRunner check
        cs_ws = self.root / "cs-ws"
        cs_ws.mkdir()
        (cs_ws / "dist").mkdir()
        bin_file = cs_ws / "dist" / "custom-bin"

        def _cs_runner(cmd: list[str], **kw):
            self.assertEqual(cmd[:2], ["sh", "-c"])
            self.assertEqual(kw["env"]["LANEBOX_SERVICE"], "go-svc")
            bin_file.write_bytes(b"#!/bin/sh\necho ok\n")
            bin_file.chmod(0o755)
            return SimpleNamespace(returncode=0, stdout="built", stderr="")

        res_cs = CustomShellBuildRunner(command="echo build", runner=_cs_runner).build(
            service="go-svc",
            branch="feat/go",
            workspace_dir=str(cs_ws),
            tag="feat-go",
        )
        self.assertTrue(res_cs["ok"])
        self.assertEqual(res_cs["artifact_path"], str(bin_file.resolve()))

        # 2. Remote SSH deploy (bridge mode) + teardown artifact cleanup
        repo_dir = self.root / "custom-repo"
        repo_dir.mkdir()
        env = self._git_env()
        subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
        (repo_dir / "main.go").write_text("package main\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo_dir), "checkout", "-b", "feat/custom-go"], check=True, capture_output=True)
        (repo_dir / "main.go").write_text("package main\n// feat\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-am", "feat"], check=True, capture_output=True, env=env)

        base_cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        ssh_node = ClusterNodeConfig(id="node-2", mode="ssh", ip="10.20.30.40", max_containers=4)
        cfg = replace(
            base_cfg,
            cluster=replace(base_cfg.cluster, nodes=(ssh_node,)),
            backend_services={
                "order-service": replace(
                    base_cfg.backend_services["order-service"],
                    repo_url=str(repo_dir),
                    builder="custom_shell",
                    build_args="echo build-go",
                    container_port=9090,
                    docker_image="alpine:3.20",
                    network_mode="bridge",
                    env=(("APP_ENV", "custom"),),
                ),
            },
        )
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "ssh-data")
        recorded_cmds: list[list[str]] = []

        def _remote_runner(cmd: list[str], **kw):
            if cmd[0] == "git":
                return subprocess.run(cmd, **kw)
            if cmd[0] == "sh":
                ws = Path(kw["cwd"])
                out = ws / "dist" / "order-app"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"binary-bytes")
                out.chmod(0o755)
                recorded_cmds.append(list(cmd))
                return SimpleNamespace(returncode=0, stdout="built", stderr="")
            recorded_cmds.append(list(cmd))
            if cmd[0] == "ssh" and any("MemAvailable" in part for part in cmd):
                return SimpleNamespace(returncode=0, stdout="8192\n---\n0\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store, runner=_remote_runner)
        scheduler = NodeScheduler(cfg)
        worker = DeployWorker(
            cfg,
            ctx.store,
            ctx.instances,
            runtime,
            scheduler,
            workspace_root=self.root / "ws",
            control_port=18099,
            cmd_runner=_remote_runner,
            health_timeout=0,
        )
        pipe = DeployPipeline(cfg, ctx.store, worker_fn=worker.execute)
        code, body = pipe.submit(
            kind="backend",
            service="order-service",
            branch="feat/custom-go",
            operator="alice",
            run_async=False,
        )
        self.assertEqual(code, 202)
        self.assertEqual(body["job"]["status"], "succeeded", body)

        flat_cmds = [" ".join(c) for c in recorded_cmds]
        self.assertTrue(any(c[0] == "ssh" and "10.20.30.40" in c and "mkdir -p /opt/lanebox/artifacts/order-service/feat-custom-go" in " ".join(c) for c in recorded_cmds), flat_cmds)
        self.assertTrue(any(c[0] == "scp" and "10.20.30.40:/opt/lanebox/artifacts/order-service/feat-custom-go/" in " ".join(c) for c in recorded_cmds), flat_cmds)
        run_cmds = [c for c in flat_cmds if "docker run" in c]
        self.assertTrue(run_cmds, flat_cmds)
        self.assertIn("-p 10.20.30.40:18100:9090", run_cmds[0])
        self.assertIn("--add-host=host.docker.internal:host-gateway", run_cmds[0])
        self.assertIn("alpine:3.20", run_cmds[0])
        self.assertIn("APP_ENV=custom", run_cmds[0])
        self.assertIn("LANEBOX_CONTROL_URL=http://127.0.0.1:18099", run_cmds[0])

        # Teardown remote service should remove remote artifact directory
        recorded_cmds.clear()
        td_code, td_body = runtime.teardown_service("order-service", "feat-custom-go", operator="alice")
        self.assertEqual(td_code, 200, td_body)
        self.assertTrue(any("rm -rf /opt/lanebox/artifacts/order-service/feat-custom-go" in " ".join(c) for c in recorded_cmds), recorded_cmds)

        # 3. Local deploy in host network_mode uses --network host + SERVER_PORT + 127.0.0.1
        host_cfg = replace(
            base_cfg,
            backend_services={
                "order-service": replace(
                    base_cfg.backend_services["order-service"],
                    repo_url=str(repo_dir),
                    builder="custom_shell",
                    build_args="echo build-host",
                    network_mode="host",
                )
            },
        )
        ctx_h = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "host-data")
        host_cmds: list[list[str]] = []

        def _host_runner(cmd: list[str], **kw):
            if cmd[0] == "git":
                return subprocess.run(cmd, **kw)
            if cmd[0] == "sh":
                ws = Path(kw["cwd"])
                jar = ws / "target" / "order-app.jar"
                jar.parent.mkdir(parents=True, exist_ok=True)
                jar.write_bytes(b"jar-bytes")
                return SimpleNamespace(returncode=0, stdout="ok", stderr="")
            host_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        rt_h = DockerRuntimeDriver(host_cfg, ctx_h.instances, ctx_h.store, runner=_host_runner)
        wk_h = DeployWorker(
            host_cfg,
            ctx_h.store,
            ctx_h.instances,
            rt_h,
            NodeScheduler(host_cfg),
            workspace_root=self.root / "ws-h",
            control_port=18099,
            cmd_runner=_host_runner,
            health_timeout=0,
        )
        c_h, r_h = DeployPipeline(host_cfg, ctx_h.store, worker_fn=wk_h.execute).submit(
            kind="backend",
            service="order-service",
            branch="feat/custom-go",
            operator="alice",
            run_async=False,
        )
        self.assertEqual(c_h, 202)
        self.assertEqual(r_h["job"]["status"], "succeeded", r_h)
        docker_run_h = " ".join(next(c for c in host_cmds if c[:2] == ["docker", "run"]))
        self.assertIn("--network host", docker_run_h)
        self.assertIn("SERVER_PORT=18100", docker_run_h)
        self.assertIn("LANEBOX_CONTROL_URL=http://127.0.0.1:18099", docker_run_h)

    def test_git_behind_commits_merge_reap_and_notifications(self) -> None:
        repo = self.root / "merge-repo"
        repo.mkdir()
        env = self._git_env()
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
        (repo / "README.md").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "v1"], check=True, capture_output=True, env=env)

        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/reap"], check=True, capture_output=True)
        (repo / "feat.txt").write_text("feature\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat"], check=True, capture_output=True, env=env)
        feat_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
        (repo / "hotfix.txt").write_text("hotfix\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "hotfix"], check=True, capture_output=True, env=env)

        subprocess.run(["git", "-C", str(repo), "checkout", "feat/reap"], check=True, capture_output=True)
        self.assertEqual(count_commits_behind(repo, target_ref="HEAD", base_branch="main"), 1)
        self.assertFalse(is_commit_merged_into_base(repo, feat_sha, base_branch="main"))

        # Merge feat/reap into main
        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "feat/reap", "-m", "merge feat"], check=True, capture_output=True, env=env)
        self.assertTrue(is_commit_merged_into_base(repo, feat_sha, base_branch="main"))

        base_cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        cfg = replace(base_cfg, cluster=replace(base_cfg.cluster, auto_teardown_merged=True))
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "reap-data")
        now = datetime.now(timezone.utc)
        future = (now + timedelta(days=2)).isoformat(timespec="seconds")
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "auth-service:feat-reap",
                {
                    "service": "auth-service",
                    "tag": "feat-reap",
                    "branch": "feat/reap",
                    "commit": feat_sha,
                    "worktree_dir": str(repo),
                    "node_id": "node-1",
                    "container_status": "Up 10m",
                    "expires_at": future,
                },
            )
        )

        def _ok_runner(cmd: list[str], **_kw):
            if "inspect" in cmd:
                return SimpleNamespace(returncode=0, stdout="running|false|0", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        events: list[dict] = []

        class _CaptureNotifier:
            def is_configured(self) -> bool:
                return True

            def send_event(self, **kw):
                events.append(kw)
                return {"ok": True, "sent": True}

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store, runner=_ok_runner)
        mon = LaneMonitor(
            cfg,
            ctx.store,
            ctx.instances,
            runtime,
            NodeScheduler(cfg),
            work_dir=self.root / "ws-reap",
            notifiers=[_CaptureNotifier()],
        )
        res = mon.run_once(auto_reap=True, now=now)
        self.assertIn("auth-service:feat-reap", res["reaped"])
        self.assertNotIn("auth-service:feat-reap", ctx.instances.read()["backend"])
        self.assertIn("merged_auto_teardown", {e["event"] for e in events})

    def test_routes_endpoints_trusted_cidrs_and_verify_service_smoke(self) -> None:
        log_file = self.root / "order-trace.log"
        log_file.write_text("INFO startup\n", encoding="utf-8")

        class _IngressStub(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                tid = self.headers.get("X-Trace-Id", "missing-trace")
                tag = self.headers.get("X-Lane-Tag", "")
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"INFO [trace_id={tid}] lane={tag} path={self.path}\n")
                raw = json.dumps({"ok": True, "traceId": tid}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Trace-Id", tid)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        ingress = _Srv(("127.0.0.1", 0), _IngressStub)
        threading.Thread(target=ingress.serve_forever, daemon=True).start()
        ing_port = ingress.server_address[1]

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "api-data")
        ctx.cfg = replace(
            ctx.cfg,
            project=replace(ctx.cfg.project, smoke_ingress_base=f"http://127.0.0.1:{ing_port}"),
        )
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-trace",
                {
                    "service": "order-service",
                    "tag": "feat-trace",
                    "branch": "feat/trace",
                    "node_id": "node-1",
                    "http_port": 18123,
                    "log_file": str(log_file),
                    "container_status": "Up 5m",
                    "expires_at": "2099-01-01T00:00:00+00:00",
                },
            )
        )
        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        api_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{api_port}"

        try:
            # Unauthenticated /api/v1/routes -> 401
            with self.assertRaises(urllib.error.HTTPError) as cm_unauth:
                urllib.request.urlopen(f"{base}/api/v1/routes", timeout=5)
            self.assertEqual(cm_unauth.exception.code, 401)

            # /internal/routes allowed directly from loopback, blocked when X-Forwarded-For is set
            with urllib.request.urlopen(f"{base}/internal/routes", timeout=5) as r_int:
                routes_int = json.loads(r_int.read().decode("utf-8"))
            self.assertEqual(routes_int["routes"]["order-service"]["feat-trace"], "http://127.0.0.1:18123")

            req_xff = urllib.request.Request(f"{base}/internal/routes", headers={"X-Forwarded-For": "10.0.0.9"})
            with self.assertRaises(urllib.error.HTTPError) as cm_xff:
                urllib.request.urlopen(req_xff, timeout=5)
            self.assertEqual(cm_xff.exception.code, 403)

            tok = "m6-admin-tok"
            with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": tok, "LANEBOX_URL": base, "LANEBOX_TOKEN": tok}, clear=False):
                req_routes = urllib.request.Request(
                    f"{base}/api/v1/routes",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                with urllib.request.urlopen(req_routes, timeout=5) as r_api:
                    routes_api = json.loads(r_api.read().decode("utf-8"))
                self.assertEqual(routes_api["routes"]["order-service"]["feat-trace"], "http://127.0.0.1:18123")

                req_smoke = urllib.request.Request(
                    f"{base}/api/v1/smoke",
                    data=json.dumps({"tag": "feat-trace", "path": "/api/orders/1", "verify_service": "order-service"}).encode("utf-8"),
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_smoke, timeout=5) as r_smk:
                    smoke_body = json.loads(r_smk.read().decode("utf-8"))
                self.assertTrue(smoke_body["ok"])
                self.assertTrue(smoke_body["log_verification"]["matched"])
                self.assertEqual(smoke_body["log_verification"]["service"], "order-service")

                self.assertEqual(lanectl.main(["routes", "--json"]), 0)
                self.assertEqual(
                    lanectl.main(["smoke", "--tag", "feat-trace", "--path", "/api/orders/1", "--verify-service", "order-service", "--json"]),
                    0,
                )
        finally:
            httpd.shutdown()
            httpd.server_close()
            ingress.shutdown()
            ingress.server_close()

    def test_init_cli_and_render_nginx_frontends_root(self) -> None:
        out_yaml = self.root / "generated-lanebox.yaml"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "lanebox",
                "init",
                "--project",
                "demo-init",
                "--domain",
                "init.example.test",
                "--out",
                str(out_yaml),
            ],
            cwd=str(REPO_ROOT),
            check=True,
            capture_output=True,
        )
        cfg = load_config(out_yaml)
        self.assertEqual(cfg.project.name, "demo-init")
        self.assertEqual(cfg.project.base_domain, "init.example.test")

        subprocess.run(
            [sys.executable, "-m", "lanebox", "validate", "--config", str(out_yaml)],
            cwd=str(REPO_ROOT),
            check=True,
            capture_output=True,
        )

        # Calling without --force fails on existing file; with --force succeeds
        dup = subprocess.run(
            [sys.executable, "-m", "lanebox", "init", "--project", "demo-init", "--domain", "init.example.test", "--out", str(out_yaml)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(dup.returncode, 0)
        subprocess.run(
            [sys.executable, "-m", "lanebox", "init", "--project", "demo-init2", "--domain", "init2.example.test", "--out", str(out_yaml), "--force"],
            cwd=str(REPO_ROOT),
            check=True,
            capture_output=True,
        )
        self.assertEqual(load_config(out_yaml).project.name, "demo-init2")

        # Nginx frontends-root static fallback rendering
        render_mod = _load_module("lanebox_render_nginx_m6", REPO_ROOT / "runtime" / "nginx" / "render_nginx.py")
        fe_root = self.root / "frontends"
        (fe_root / "feat-ui" / "dist").mkdir(parents=True)
        (fe_root / "feat-ui" / "dist" / "index.html").write_text("<html>lane</html>", encoding="utf-8")
        conf = render_mod.render_nginx_config(cfg, tls=False, frontends_root=fe_root)
        self.assertIn("map $subdomain_lane $lane_fe_dir", conf)
        self.assertIn("error_page 404 = @upstream_fallback;", conf)
        self.assertIn("try_files", conf)
        self.assertIn("@upstream_fallback", conf)
