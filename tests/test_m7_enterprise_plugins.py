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
import zipfile

from cli import lanectl
from lanebox.api.server import create_http_server
from lanebox.app import build_context, build_merge_detectors
from lanebox.auth import CompositeAuthProvider, ForwardAuthProvider, LocalTokenAuthProvider
from lanebox.config import load_config, validate_config_dict
from lanebox.core.artifact_gc import prune_artifacts
from lanebox.core.deploy_pipeline import DeployPipeline
from lanebox.core.deploy_worker import DeployWorker
from lanebox.core.monitor import LaneMonitor
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.core.scheduler import NodeScheduler
from lanebox.plugins.builders.fast_patch import (
    FastPatchBuildRunner,
    analyze_fast_patch_eligibility,
    patch_spring_boot_jar,
)
from lanebox.plugins.registries.nacos import NacosRegistryAdapter
from lanebox.plugins.vcs import GitHubMergeDetector, GitLabMergeDetector, GitLocalMergeDetector, GitSSHMergeDetector
from lanebox.store.sqlite_store import SQLiteStore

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


class M7EnterprisePluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lanebox-m7-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dynamic_plugin_modules_ext_routes_and_cli_plugins(self) -> None:
        plug_file = self.root / "tmp_m7_enterprise_pack.py"
        plug_file.write_text(
            """
from lanebox.plugins.base import Identity

class CustomHeaderAuth:
    def authenticate(self, headers, *, client_ip: str = ""):
        u = (headers.get("X-Custom-User") or headers.get("x-custom-user") or "").strip()
        if not u:
            return None
        return Identity(user_id=u, operator=u, role="member", auth_source="custom_plugin")

class CustomPackBuilder:
    name = "custom_pack_builder"
    def __init__(self, *, build_args: str = "", runner=None):
        self.build_args = build_args
    def build(self, *, service: str, branch: str, workspace_dir: str, force_clean: bool = False):
        return {"ok": True, "builder": self.name, "artifact_path": workspace_dir + "/out.jar"}

class LabelHook:
    name = "label-hook"
    def before_run(self, *, service, tag, node, cmd, env_vars):
        cmd.extend(["--label", f"pack.lane={tag}"])
        env_vars["PACK_HOOK"] = "enabled"

class DemoWorkbench:
    plugin_id = "demo_wb"
    def describe(self):
        return {"plugin_id": "demo_wb", "name": "Demo WB", "enabled": "true"}

def _handle_ext(method, subpath, qs, body, ident, ctx):
    return 200, {"ok": True, "method": method, "subpath": subpath, "qs": qs, "body": body, "user": ident.operator}

def register_lanebox_plugin(registry, cfg):
    registry.register_auth_provider(CustomHeaderAuth())
    registry.register_builder("custom_pack_builder", CustomPackBuilder)
    registry.register_container_hook(LabelHook())
    registry.register_workbench_plugin(DemoWorkbench())
    registry.register_ext_route("demo", _handle_ext)
""",
            encoding="utf-8",
        )

        cfg_yaml = self.root / "plugin-lanebox.yaml"
        cfg_yaml.write_text(
            """
project:
  name: ext-demo
  base_domain: ext.example.test
  upstream_gateway: http://127.0.0.1:8080
plugins:
  modules:
    - tmp_m7_enterprise_pack
services:
  backend:
    order-service:
      repo_url: https://github.com/example-org/order-service.git
      builder: custom_pack_builder
      volumes:
        - /host/cfg:/app/cfg:ro
""",
            encoding="utf-8",
        )
        sys.path.insert(0, str(self.root))
        try:
            ctx = build_context(cfg_yaml, self.root / "ctx-data")
            self.assertEqual(ctx.plugin_registry.loaded_modules, ["tmp_m7_enterprise_pack"])
            self.assertIn("custom_pack_builder", ctx.plugin_registry.builders)
            self.assertEqual(len(ctx.plugin_registry.container_hooks), 1)

            httpd = create_http_server(ctx, host="127.0.0.1", port=0)
            api_port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{api_port}"
            try:
                req_get = urllib.request.Request(
                    f"{base}/api/v1/ext/demo/hello?foo=bar",
                    headers={"X-Custom-User": "ext-alice"},
                )
                with urllib.request.urlopen(req_get, timeout=5) as r:
                    d_get = json.loads(r.read().decode("utf-8"))
                self.assertEqual(d_get["user"], "ext-alice")
                self.assertEqual(d_get["subpath"], "/hello")
                self.assertEqual(d_get["qs"]["foo"], ["bar"])

                req_post = urllib.request.Request(
                    f"{base}/api/v1/ext/demo/submit",
                    data=json.dumps({"action": "sync"}).encode("utf-8"),
                    headers={"X-Custom-User": "ext-alice", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_post, timeout=5) as rp:
                    d_post = json.loads(rp.read().decode("utf-8"))
                self.assertEqual(d_post["method"], "POST")
                self.assertEqual(d_post["body"]["action"], "sync")

                # Missing extension -> 404
                with self.assertRaises(urllib.error.HTTPError) as cm_nf:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/v1/ext/missing/ping", headers={"X-Custom-User": "ext-alice"}),
                        timeout=5,
                    )
                self.assertEqual(cm_nf.exception.code, 404)

                # GET /api/v1/plugins & CLI plugins
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/plugins", headers={"X-Custom-User": "ext-alice"}),
                    timeout=5,
                ) as rpl:
                    pl_data = json.loads(rpl.read().decode("utf-8"))
                pids = {p["plugin_id"] for p in pl_data["plugins"]}
                self.assertIn("demo_wb", pids)
                self.assertIn("builder:custom_pack_builder", pids)
                self.assertEqual(pl_data["loaded_modules"], ["tmp_m7_enterprise_pack"])

                with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": "adm-tok", "LANEBOX_URL": base, "LANEBOX_TOKEN": "adm-tok"}, clear=False):
                    self.assertEqual(lanectl.main(["plugins", "--json"]), 0)
            finally:
                httpd.shutdown()
                httpd.server_close()
        finally:
            if str(self.root) in sys.path:
                sys.path.remove(str(self.root))
            sys.modules.pop("tmp_m7_enterprise_pack", None)

    def test_forward_auth_provider_and_composite_chain(self) -> None:
        store = SQLiteStore(self.root / "auth.db")
        fa = ForwardAuthProvider(
            trusted_cidrs=("10.20.0.0/16",),
            user_header="X-Forwarded-User",
            role_header="X-Forwarded-Role",
            admin_users=("platform-lead",),
        )
        comp = CompositeAuthProvider([fa, LocalTokenAuthProvider(store, admin_token_env="TEST_FA_ADM")])

        # Loopback trusted
        id_loop = comp.authenticate({"X-Forwarded-User": "bob"}, client_ip="127.0.0.1")
        self.assertIsNotNone(id_loop)
        assert id_loop is not None
        self.assertEqual(id_loop.operator, "bob")
        self.assertEqual(id_loop.role, "member")
        self.assertEqual(id_loop.auth_source, "forward_auth")

        # Trusted CIDR + admin user promotion
        id_cidr = comp.authenticate({"X-Forwarded-User": "platform-lead"}, client_ip="10.20.30.40")
        self.assertIsNotNone(id_cidr)
        assert id_cidr is not None
        self.assertEqual(id_cidr.role, "admin")

        # Untrusted IP rejected for Forward-Auth
        self.assertIsNone(comp.authenticate({"X-Forwarded-User": "bob"}, client_ip="203.0.113.9"))

        # Falls back to Bearer token when untrusted Forward-Auth IP sends Bearer token
        with patch.dict(os.environ, {"TEST_FA_ADM": "adm-secret"}, clear=False):
            id_tok = comp.authenticate({"Authorization": "Bearer adm-secret", "X-Forwarded-User": "spoof"}, client_ip="203.0.113.9")
            self.assertIsNotNone(id_tok)
            assert id_tok is not None
            self.assertEqual(id_tok.auth_source, "admin_token")

    def test_fast_patch_eligibility_jar_zip_stored_and_runner(self) -> None:
        self.assertTrue(analyze_fast_patch_eligibility(["order-app/src/main/java/com/acme/OrderController.java"])[0])
        self.assertFalse(analyze_fast_patch_eligibility(["README.md", "docs/design.md"])[0])
        self.assertFalse(analyze_fast_patch_eligibility(["pom.xml"])[0])
        self.assertFalse(analyze_fast_patch_eligibility(["order-api/src/main/java/com/acme/OrderApi.java"])[0])
        self.assertFalse(analyze_fast_patch_eligibility(["src/main/java/com/acme/dto/OrderDTO.java"])[0])
        self.assertFalse(analyze_fast_patch_eligibility(["db/migration/V2__x.sql"])[0])

        # Verify patch_spring_boot_jar preserves ZIP_STORED on BOOT-INF/lib/
        base_jar = self.root / "base.jar"
        with zipfile.ZipFile(base_jar, "w") as zf:
            zf.writestr("BOOT-INF/lib/spring-core.jar", b"nested-jar-bytes", compress_type=zipfile.ZIP_STORED)
            zf.writestr("BOOT-INF/classes/com/acme/Demo.class", b"old-class", compress_type=zipfile.ZIP_DEFLATED)

        cls_dir = self.root / "ws" / "target" / "classes"
        (cls_dir / "com" / "acme").mkdir(parents=True)
        (cls_dir / "com" / "acme" / "Demo.class").write_bytes(b"new-class")
        (cls_dir / "com" / "acme" / "Added.class").write_bytes(b"added-class")

        out_jar = self.root / "patched.jar"
        res_patch = patch_spring_boot_jar(base_jar, [cls_dir], out_jar)
        self.assertEqual(res_patch["patched_files"], 2)
        with zipfile.ZipFile(out_jar, "r") as zout:
            self.assertEqual(zout.getinfo("BOOT-INF/lib/spring-core.jar").compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zout.read("BOOT-INF/lib/spring-core.jar"), b"nested-jar-bytes")
            self.assertEqual(zout.read("BOOT-INF/classes/com/acme/Demo.class"), b"new-class")
            self.assertEqual(zout.read("BOOT-INF/classes/com/acme/Added.class"), b"added-class")

        # Runner fast patch + full fallback
        ran_cmds: list[list[str]] = []

        def _fake_mvn(cmd, **kw):
            ran_cmds.append(list(cmd))
            if "package" in cmd:
                tdir = Path(kw["cwd"]) / "target"
                tdir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(tdir / "app-full.jar", "w") as zf:
                    zf.writestr("BOOT-INF/lib/a.jar", b"lib", compress_type=zipfile.ZIP_STORED)
            return SimpleNamespace(returncode=0, stdout="OK", stderr="")

        runner = FastPatchBuildRunner(runner=_fake_mvn)
        fp_ok = runner.build(
            service="order-service",
            branch="feat/fp",
            workspace_dir=str(self.root / "ws"),
            tag="feat-fp",
            base_jar=base_jar,
            output_jar=self.root / "out-fp.jar",
            changed_files=["src/main/java/com/acme/Controller.java"],
        )
        self.assertTrue(fp_ok["ok"])
        self.assertEqual(fp_ok["mode"], "fast_patch")
        self.assertIn("compile", ran_cmds[-1])

        fp_fb = runner.build(
            service="order-service",
            branch="feat/fp",
            workspace_dir=str(self.root / "ws"),
            tag="feat-fp",
            base_jar=base_jar,
            changed_files=["src/main/java/com/acme/dto/ItemDTO.java"],
        )
        self.assertTrue(fp_fb["ok"])
        self.assertEqual(fp_fb["mode"], "full_fallback")
        self.assertIn("package", ran_cmds[-1])

    def test_vcs_merge_detectors_and_grace_period_monitor(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
        recent_iso = (now - timedelta(minutes=5)).isoformat()
        old_iso = (now - timedelta(minutes=45)).isoformat()
        current_merged_at = [recent_iso]

        class _VcsHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if "/merge_requests" in self.path:
                    body = [{"source_branch": "feat/mr", "merged_at": current_merged_at[0]}]
                elif "/pulls" in self.path:
                    body = [{"head": {"ref": "feat/mr"}, "merged_at": current_merged_at[0]}]
                else:
                    body = []
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = _Srv(("127.0.0.1", 0), _VcsHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            gl = GitLabMergeDetector(f"{base}/api/v4", {"auth-service": "grp/auth"})
            gh = GitHubMergeDetector({"auth-service": "org/auth"}, api_url=base)
            r_gl = gl.is_merged(service="auth-service", branch="feat/mr", commit_sha="abc")
            r_gh = gh.is_merged(service="auth-service", branch="feat/mr", commit_sha="abc")
            self.assertTrue(r_gl["merged"])
            self.assertTrue(r_gh["merged"])

            cfg = validate_config_dict(
                {
                    "project": {"base_domain": "v4.example.test"},
                    "cluster": {"auto_teardown_merged": True, "merged_grace_minutes": 30},
                    "services": {"backend": {"auth-service": {"repo_url": "https://github.com/example-org/auth.git"}}},
                }
            )
            ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "grace-data")
            ctx.instances.update(
                lambda d: d["backend"].__setitem__(
                    "auth-service:feat-mr",
                    {
                        "service": "auth-service",
                        "tag": "feat-mr",
                        "branch": "feat/mr",
                        "commit": "abc123",
                        "node_id": "node-1",
                        "container_status": "Up 5m",
                        "expires_at": "2099-01-01T00:00:00+00:00",
                    },
                )
            )
            runtime = DockerRuntimeDriver(
                cfg,
                ctx.instances,
                ctx.store,
                runner=lambda cmd, **_kw: SimpleNamespace(
                    returncode=0,
                    stdout="running|false|0" if "inspect" in cmd else "",
                    stderr="",
                ),
            )
            mon = LaneMonitor(
                cfg,
                ctx.store,
                ctx.instances,
                runtime,
                NodeScheduler(cfg),
                merge_detectors=[gl],
                work_dir=self.root / "ws-mon",
            )
            # First sweep within 30m grace window: defer teardown
            res1 = mon.run_once(auto_reap=True, now=now)
            self.assertNotIn("auth-service:feat-mr", res1["reaped"])
            self.assertIn("auth-service:feat-mr", ctx.instances.read()["backend"])

            # After grace window: tear down
            current_merged_at[0] = old_iso
            res2 = mon.run_once(auto_reap=True, now=now)
            self.assertIn("auth-service:feat-mr", res2["reaped"])
            self.assertNotIn("auth-service:feat-mr", ctx.instances.read()["backend"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_git_ssh_detector_uses_fresh_target_history_and_full_deployed_sha(self) -> None:
        env = {**os.environ, "GIT_AUTHOR_NAME": "LaneBox", "GIT_AUTHOR_EMAIL": "lanebox@example.test",
               "GIT_COMMITTER_NAME": "LaneBox", "GIT_COMMITTER_EMAIL": "lanebox@example.test"}
        remote_work = self.root / "remote-work"
        remote_work.mkdir()
        subprocess.run(["git", "init", "-b", "master", str(remote_work)], check=True, capture_output=True)

        def commit(path: Path, name: str, content: str) -> str:
            (path / name).write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(path), "add", name], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(path), "commit", "-m", name], check=True, capture_output=True, env=env)
            return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()

        base_sha = commit(remote_work, "base.txt", "base\n")
        subprocess.run(["git", "-C", str(remote_work), "checkout", "-b", "feature"], check=True, capture_output=True)
        feature_sha = commit(remote_work, "feature.txt", "feature\n")
        subprocess.run(["git", "-C", str(remote_work), "checkout", "master"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(remote_work), "merge", "--no-ff", "feature", "-m", "merge feature"],
                       check=True, capture_output=True, env=env)
        bare = self.root / "trusted.git"
        subprocess.run(["git", "-C", str(remote_work), "checkout", "-b", "unmerged", base_sha], check=True, capture_output=True)
        unmerged_sha = commit(remote_work, "unmerged.txt", "not in master\n")
        subprocess.run(["git", "-C", str(remote_work), "checkout", "master"], check=True, capture_output=True)
        subprocess.run(["git", "clone", "--bare", str(remote_work), str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "--git-dir", str(bare), "config", "uploadpack.allowFilter", "true"], check=True, capture_output=True)
        deployed = self.root / "deployed"
        subprocess.run(["git", "clone", str(bare), str(deployed)], check=True, capture_output=True)
        ssh_url = "ssh://git@trusted.example.test/team/repository.git"
        real_run = subprocess.run

        def local_remote_run(command, *args, **kwargs):
            cmd = list(command)
            if len(cmd) > 3 and cmd[0] == "git" and "fetch" in cmd:
                cmd[cmd.index(ssh_url)] = str(bare)
            return real_run(cmd, *args, **kwargs)

        detector = GitSSHMergeDetector({"orders": ssh_url}, target_branch="master")
        # Mirror deploy sync's fetch-then-diff/reset window: FETCH_HEAD identifies feature.
        subprocess.run(["git", "-C", str(deployed), "fetch", "origin", "feature"], check=True, capture_output=True)
        fetch_head_before = (deployed / ".git" / "FETCH_HEAD").read_bytes()
        build_commit_before = subprocess.check_output(["git", "-C", str(deployed), "rev-parse", "FETCH_HEAD"], text=True).strip()
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=local_remote_run):
            result = detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                        worktree_dir=str(deployed))
            self.assertTrue(result["merged"])
            self.assertEqual(result["source"], "git_ssh")
            self.assertEqual((deployed / ".git" / "FETCH_HEAD").read_bytes(), fetch_head_before)
            self.assertEqual(subprocess.check_output(["git", "-C", str(deployed), "rev-parse", "FETCH_HEAD"], text=True).strip(), build_commit_before)
            self.assertTrue(any(ref.startswith("refs/lanebox/merge-target/") for ref in
                                subprocess.check_output(["git", "-C", str(deployed), "for-each-ref", "--format=%(refname)", "refs/lanebox"], text=True).splitlines()))
            subprocess.run(["git", "-C", str(deployed), "reset", "--hard", "FETCH_HEAD"], check=True, capture_output=True)
            self.assertEqual(subprocess.check_output(["git", "-C", str(deployed), "rev-parse", "HEAD"], text=True).strip(), build_commit_before)
            self.assertFalse(detector.is_merged(service="orders", branch="feature", commit_sha="abc",
                                                worktree_dir=str(deployed))["merged"])
            missing_commit = detector.is_merged(service="orders", branch="feature", commit_sha="f" * 40,
                                                worktree_dir=str(deployed))
            self.assertFalse(missing_commit["merged"])
            self.assertEqual(missing_commit["reason"], "deployed_commit_missing")
            self.assertFalse(detector.is_merged(service="wrong-service", branch="feature", commit_sha=feature_sha,
                                                worktree_dir=str(deployed))["merged"])
        blobless = self.root / "blobless-deployed"
        subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", "--branch", "feature",
                        f"file://{bare}", str(blobless)], check=True, capture_output=True)
        self.assertEqual(subprocess.check_output(["git", "-C", str(blobless), "config", "--get", "remote.origin.promisor"], text=True).strip(), "true")
        missing_before = subprocess.check_output(
            ["git", "-C", str(blobless), "rev-list", "--objects", "--missing=print", "HEAD"], text=True
        ).splitlines()
        missing_blobs_before = {line[1:] for line in missing_before if line.startswith("?")}
        self.assertTrue(missing_blobs_before)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=local_remote_run):
            blobless_result = detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                                 worktree_dir=str(blobless))
        self.assertTrue(blobless_result["merged"])
        subprocess.run(["git", "-C", str(blobless), "fetch", "--filter=blob:none", "origin", "unmerged"],
                       check=True, capture_output=True)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=local_remote_run):
            blobless_negative = detector.is_merged(service="orders", branch="unmerged", commit_sha=unmerged_sha,
                                                   worktree_dir=str(blobless))
        self.assertFalse(blobless_negative["merged"])
        self.assertEqual(blobless_negative["reason"], "not_ancestor")
        missing_after = subprocess.check_output(
            ["git", "-C", str(blobless), "rev-list", "--objects", "--missing=print", "HEAD"], text=True
        ).splitlines()
        missing_blobs_after = {line[1:] for line in missing_after if line.startswith("?")}
        self.assertEqual(missing_blobs_after, missing_blobs_before)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=OSError("private remote detail")):
            failed = detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                        worktree_dir=str(deployed))
        self.assertFalse(failed["merged"])
        self.assertEqual(failed["reason"], "git_command_error")
        def failed_fetch(command, *args, **kwargs):
            cmd = list(command)
            if cmd[0] == "git" and "fetch" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "sensitive remote error")
            return real_run(cmd, *args, **kwargs)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=failed_fetch):
            fetch_failed = detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                              worktree_dir=str(deployed))
        self.assertFalse(fetch_failed["merged"])
        self.assertEqual(fetch_failed["reason"], "fetch_failed")

        unsupported_worktree = self.root / "unsupported-filter-worktree"
        subprocess.run(["git", "clone", str(bare), str(unsupported_worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(unsupported_worktree), "fetch", "origin", "feature"], check=True, capture_output=True)
        unsupported_detector = GitSSHMergeDetector({"orders": ssh_url}, target_branch="master")
        fetch_head_before_probe = (unsupported_worktree / ".git" / "FETCH_HEAD").read_bytes()

        def unsupported_filter_probe(command, *args, **kwargs):
            cmd = list(command)
            if "fetch" in cmd and "--dry-run" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "warning: filtering not recognized by server, ignoring\n")
            if ssh_url in cmd:
                cmd[cmd.index(ssh_url)] = str(bare)
            return real_run(cmd, *args, **kwargs)

        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=unsupported_filter_probe):
            unsupported = unsupported_detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                                         worktree_dir=str(unsupported_worktree))
        self.assertFalse(unsupported["merged"])
        self.assertEqual(unsupported["reason"], "blob_filter_unsupported")
        self.assertEqual((unsupported_worktree / ".git" / "FETCH_HEAD").read_bytes(), fetch_head_before_probe)
        self.assertEqual(subprocess.check_output(
            ["git", "-C", str(unsupported_worktree), "for-each-ref", "--format=%(refname)", "refs/lanebox/merge-target"], text=True
        ).strip(), "")

        shallow = self.root / "shallow"
        subprocess.run(["git", "clone", "--depth", "1", f"file://{bare}", str(shallow)], check=True, capture_output=True)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=local_remote_run):
            shallow_result = detector.is_merged(service="orders", branch="feature", commit_sha=feature_sha,
                                                 worktree_dir=str(shallow))
        self.assertFalse(shallow_result["merged"])
        self.assertEqual(shallow_result["reason"], "shallow_or_unverifiable_repository")

    def test_git_ssh_assembly_and_monitor_ignore_stale_local_merge_confirmation(self) -> None:
        env = {**os.environ, "GIT_AUTHOR_NAME": "LaneBox", "GIT_AUTHOR_EMAIL": "lanebox@example.test",
               "GIT_COMMITTER_NAME": "LaneBox", "GIT_COMMITTER_EMAIL": "lanebox@example.test"}
        remote_work = self.root / "monitor-remote-work"
        remote_work.mkdir()
        subprocess.run(["git", "init", "-b", "master", str(remote_work)], check=True, capture_output=True)

        def commit(path: Path, filename: str, content: str) -> str:
            (path / filename).write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(path), "add", filename], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(path), "commit", "-m", filename], check=True, capture_output=True, env=env)
            return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()

        base_sha = commit(remote_work, "base.txt", "base\n")
        subprocess.run(["git", "-C", str(remote_work), "checkout", "-b", "feature"], check=True, capture_output=True)
        feature_sha = commit(remote_work, "feature.txt", "feature\n")
        subprocess.run(["git", "-C", str(remote_work), "checkout", "master"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(remote_work), "merge", "--no-ff", "feature", "-m", "merge feature"],
                       check=True, capture_output=True, env=env)
        merged_sha = subprocess.check_output(["git", "-C", str(remote_work), "rev-parse", "HEAD"], text=True).strip()
        bare = self.root / "monitor-trusted.git"
        subprocess.run(["git", "clone", "--bare", str(remote_work), str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "--git-dir", str(bare), "config", "uploadpack.allowFilter", "true"], check=True, capture_output=True)
        deployed = self.root / "monitor-deployed"
        subprocess.run(["git", "clone", str(bare), str(deployed)], check=True, capture_output=True)
        # A deployment worktree retains this old positive ref after the trusted remote moves back.
        ssh_url = "ssh://git@trusted.example.test/team/orders.git"
        local_run = subprocess.run

        def map_remote(command, *args, **kwargs):
            cmd = list(command)
            if cmd and cmd[0] == "git" and ssh_url in cmd:
                cmd[cmd.index(ssh_url)] = str(bare)
            return local_run(cmd, *args, **kwargs)

        stale_local = GitLocalMergeDetector().is_merged(
            service="orders", branch="feature", commit_sha=feature_sha, worktree_dir=str(deployed)
        )
        self.assertTrue(stale_local["merged"])

        empty_mapping = build_merge_detectors({"type": "git_ssh"}, [GitLocalMergeDetector()])
        self.assertEqual([det.name for det in empty_mapping], ["git_ssh"])
        empty_result = empty_mapping[0].is_merged(
            service="orders", branch="feature", commit_sha=feature_sha, worktree_dir=str(deployed)
        )
        self.assertFalse(empty_result["merged"])
        cfg = validate_config_dict({
            "project": {"base_domain": "v4.example.test"},
            "cluster": {"auto_teardown_merged": True, "merged_grace_minutes": 0},
            "services": {"backend": {"orders": {"repo_url": ssh_url}}},
        })
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "ssh-authoritative-monitor")
        deployed_at = "2026-12-14T10:00:00+00:00"
        prior_detection = "2026-12-14T10:05:00+00:00"
        ctx.instances.update(lambda d: d["backend"].__setitem__("orders:feat", {
            "service": "orders", "tag": "feat", "branch": "feature", "commit": feature_sha[:7],
            "deployed_commit_sha": feature_sha, "deployed_at": deployed_at,
            "merged_detected_at": prior_detection, "merged_detected_deployment_id": f"{feature_sha}:{deployed_at}",
            "worktree_dir": str(deployed), "node_id": "node-1", "container_status": "Up",
            "expires_at": "2099-01-01T00:00:00+00:00"}))
        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store,
                                      runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
        detectors = build_merge_detectors({
            "type": "git_ssh", "target_branch": "master", "repositories": {"orders": ssh_url},
        }, [GitLocalMergeDetector()])
        # Include the old implicit fallback to verify monitor's SSH policy independently of app assembly.
        monitor = LaneMonitor(cfg, ctx.store, ctx.instances, runtime, NodeScheduler(cfg),
                              merge_detectors=detectors + [GitLocalMergeDetector()], work_dir=self.root)
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)

        subprocess.run(["git", "-C", str(bare), "update-ref", "refs/heads/master", base_sha], check=True, capture_output=True)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=map_remote):
            result = monitor.run_once(auto_reap=True, now=now)
        self.assertNotIn("orders:feat", result["reaped"])
        current = ctx.instances.read()["backend"]["orders:feat"]
        self.assertNotIn("merged_detected_at", current)
        self.assertNotIn("merged_detected_deployment_id", current)

        # An SSH check error and absent deployment SHA must also invalidate old grace state.
        ctx.instances.update(lambda d: d["backend"]["orders:feat"].update(
            merged_detected_at=prior_detection,
            merged_detected_deployment_id=f"{feature_sha}:{deployed_at}"))
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=OSError("private remote detail")):
            failed = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=1))
        self.assertNotIn("orders:feat", failed["reaped"])
        self.assertNotIn("merged_detected_at", ctx.instances.read()["backend"]["orders:feat"])
        ctx.instances.update(lambda d: d["backend"]["orders:feat"].update(
            deployed_commit_sha="", merged_detected_at=prior_detection,
            merged_detected_deployment_id=f"{feature_sha}:{deployed_at}"))
        missing_sha = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=2))
        self.assertNotIn("orders:feat", missing_sha["reaped"])
        self.assertNotIn("merged_detected_at", ctx.instances.read()["backend"]["orders:feat"])

        # Zero configured grace reaps on the first authoritative positive result.
        def clear_positive_confirmation(doc: dict) -> None:
            meta = doc["backend"]["orders:feat"]
            meta["deployed_commit_sha"] = feature_sha
            meta.pop("merged_detected_at", None)
            meta.pop("merged_detected_deployment_id", None)
        ctx.instances.update(clear_positive_confirmation)
        subprocess.run(["git", "-C", str(bare), "update-ref", "refs/heads/master", merged_sha], check=True, capture_output=True)
        with patch("lanebox.plugins.vcs.merge_detectors.subprocess.run", side_effect=map_remote):
            first = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=3))
        self.assertIn("orders:feat", first["reaped"])

    def test_git_ssh_merge_confirmation_grace_is_deployment_scoped_and_dry_run(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        cfg = validate_config_dict({"project": {"base_domain": "v4.example.test"},
                                    "cluster": {"auto_teardown_merged": True, "merged_grace_minutes": 30},
                                    "services": {"backend": {"orders": {"repo_url": "ssh://git@host.example.test/team/orders.git"}}}})
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "ssh-grace-data")
        initial_sha = "a" * 40
        ctx.instances.update(lambda d: d["backend"].__setitem__("orders:feat", {
            "service": "orders", "tag": "feat", "branch": "feat/x", "commit": initial_sha[:7],
            "deployed_commit_sha": initial_sha, "deployed_at": "2026-12-14T11:00:00+00:00",
            "worktree_dir": str(self.root), "node_id": "node-1", "container_status": "Up",
            "expires_at": "2099-01-01T00:00:00+00:00"}))
        class _Merged(GitSSHMergeDetector):
            def __init__(self):
                super().__init__({})

            def is_merged(self, **_kwargs):
                return {"merged": True, "merged_at": "", "source": "git_ssh"}
        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store,
                                      runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
        monitor = LaneMonitor(cfg, ctx.store, ctx.instances, runtime, NodeScheduler(cfg),
                              merge_detectors=[_Merged()], work_dir=self.root,
                              merge_dry_run=True)
        result = monitor.run_once(auto_reap=True, now=now)
        self.assertNotIn("orders:feat", result["reaped"])
        saved = ctx.instances.read()["backend"]["orders:feat"]
        self.assertEqual(saved["merged_detected_deployment_id"], f"{initial_sha}:2026-12-14T11:00:00+00:00")
        ctx.instances.update(lambda d: d["backend"]["orders:feat"].update(
            deployed_commit_sha="b" * 40, commit="bbbbbbb"))
        result = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=31))
        self.assertNotIn("orders:feat", result["reaped"])
        saved = ctx.instances.read()["backend"]["orders:feat"]
        self.assertEqual(saved["merged_detected_deployment_id"], f"{'b' * 40}:2026-12-14T11:00:00+00:00")
        monitor.merge_dry_run = False
        after_reset = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=60))
        self.assertNotIn("orders:feat", after_reset["reaped"])
        after_grace = monitor.run_once(auto_reap=True, now=now + timedelta(minutes=62))
        self.assertIn("orders:feat", after_grace["reaped"])

    def test_git_ssh_frontend_reaping_is_scoped_graced_and_skips_active_deploys(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        cfg = validate_config_dict({"project": {"base_domain": "v4.example.test"},
                                    "cluster": {"auto_teardown_merged": True, "merged_grace_minutes": 30},
                                    "services": {"frontend": {"web-console": {
                                        "repo_url": "ssh://git@host/team/web.git",
                                        "frontend_versions_root": str(self.root / "srv" / "front" / "versions"),
                                    }}}})
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "frontend-ssh-reap")
        worktree = self.root / "frontend-worktree"
        subprocess.run(["git", "init", str(worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "test@example.test"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "Test"], check=True)
        (worktree / "src.txt").write_text("build", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "src.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-m", "frontend build"], check=True, capture_output=True)
        sha = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
        dist = self.root / "srv" / "front" / "versions" / "feat"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("app", encoding="utf-8")
        baseline_dist = self.root / "srv" / "front" / "versions" / "baseline"
        baseline_dist.mkdir(parents=True)
        (baseline_dist / "index.html").write_text("baseline", encoding="utf-8")
        ctx.instances.update(lambda d: d["frontend"].update({
            "feat": {"service": "web-console", "tag": "feat", "branch": "feat/x", "commit": sha[:7],
                     "deployed_commit_sha": sha, "deployed_at": "2026-12-14T11:00:00+00:00",
                     "worktree_dir": str(worktree), "dist_path": str(dist), "expires_at": "2099-01-01T00:00:00+00:00"},
            "baseline": {"service": "web-console", "tag": "baseline", "deployed_commit_sha": sha,
                         "deployed_at": "2026-12-14T11:00:00+00:00", "dist_path": str(dist)},
            "other": {"service": "admin-ui", "tag": "other", "branch": "feat/y", "deployed_commit_sha": sha,
                      "deployed_at": "2026-12-14T11:00:00+00:00", "dist_path": str(self.root / "frontends" / "other")}}))
        backend_meta = {"service": "web-console", "tag": "feat", "deployed_commit_sha": "b" * 40,
                        "deployed_at": "2026-12-14T11:00:00+00:00", "expires_at": "2099-01-01T00:00:00+00:00"}
        ctx.instances.update(lambda d: d["backend"].__setitem__("web-console:feat", backend_meta))

        class _Merged(GitSSHMergeDetector):
            def __init__(self):
                super().__init__({"web-console": "ssh://git@host/team/web.git"})

            def is_merged(self, **kwargs):
                return {"merged": kwargs["service"] == "web-console" and kwargs["commit_sha"] == sha,
                        "source": "git_ssh"}

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store,
                                      runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
        monitor = LaneMonitor(cfg, ctx.store, ctx.instances, runtime, NodeScheduler(cfg),
                              merge_detectors=[_Merged()], work_dir=self.root)
        first = monitor.run_once(now=now)
        self.assertNotIn("frontend:web-console:feat", first["reaped"])
        self.assertEqual(ctx.instances.read()["frontend"]["feat"]["merged_detected_deployment_id"],
                         f"web-console:feat:{sha}:2026-12-14T11:00:00+00:00")
        ctx.store.upsert_job("frontend-in-flight", kind="frontend", service="web-console", tag="feat", status="running")
        blocked = monitor.run_once(now=now + timedelta(minutes=31))
        self.assertNotIn("frontend:web-console:feat", blocked["reaped"])
        self.assertIn("feat", ctx.instances.read()["frontend"])
        ctx.store.upsert_job("frontend-in-flight", kind="frontend", service="web-console", tag="feat", status="succeeded")
        # A stale deployed SHA that conflicts with the worktree cannot inherit the old marker.
        ctx.instances.update(lambda d: d["frontend"]["feat"].update(deployed_commit_sha="b" * 40))
        conflict = monitor.run_once(now=now + timedelta(minutes=32))
        self.assertNotIn("frontend:web-console:feat", conflict["reaped"])
        self.assertIn("feat", ctx.instances.read()["frontend"])
        self.assertNotIn("merged_detected_at", ctx.instances.read()["frontend"]["feat"])
        ctx.instances.update(lambda d: d["frontend"]["feat"].update(deployed_commit_sha=sha))
        monitor.run_once(now=now + timedelta(minutes=33))  # matching identity starts a fresh grace period
        shared = monitor.run_once(now=now + timedelta(minutes=64))
        self.assertNotIn("frontend:web-console:feat", shared["reaped"])
        self.assertIn("feat", ctx.instances.read()["frontend"])
        self.assertTrue(dist.exists())
        self.assertEqual(ctx.store.list_audit(limit=1)[0]["result"], "failed")
        ctx.instances.update(lambda d: d["frontend"]["baseline"].update(dist_path=str(baseline_dist)))
        reaped = monitor.run_once(now=now + timedelta(minutes=65))
        self.assertIn("frontend:web-console:feat", reaped["reaped"])
        current = ctx.instances.read()["frontend"]
        self.assertNotIn("feat", current)
        self.assertIn("baseline", current)
        self.assertIn("other", current)
        self.assertIn("web-console:feat", ctx.instances.read()["backend"])
        self.assertFalse(dist.exists())
        self.assertTrue(baseline_dist.exists())
        self.assertEqual(ctx.store.list_audit(limit=10)[0]["operator"], "system-merge-reaper")

    def test_git_ssh_frontend_cleanup_failure_keeps_registration_and_records_failed_audit(self) -> None:
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        worktree = self.root / "cleanup-failure-worktree"
        subprocess.run(["git", "init", str(worktree)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.email", "test@example.test"], check=True)
        subprocess.run(["git", "-C", str(worktree), "config", "user.name", "Test"], check=True)
        (worktree / "src.txt").write_text("build", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "src.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "commit", "-m", "frontend build"], check=True, capture_output=True)
        sha = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
        cfg = validate_config_dict({"project": {"base_domain": "v4.example.test"},
                                    "cluster": {"auto_teardown_merged": True},
                                    "services": {"frontend": {"web-console": {
                                        "repo_url": "ssh://git@host/team/web.git",
                                        "frontend_versions_root": str(self.root / "custom-versions"),
                                    }}}})
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "cleanup-failure-data")
        dist = self.root / "custom-versions" / "feat"
        dist.mkdir(parents=True)
        ctx.instances.update(lambda d: d["frontend"].__setitem__("feat", {
            "service": "web-console", "tag": "feat", "branch": "feat/x", "deployed_commit_sha": sha,
            "deployed_at": "2026-12-14T11:00:00+00:00", "merged_detected_at": "2026-12-14T11:00:00+00:00",
            "merged_detected_deployment_id": f"web-console:feat:{sha}:2026-12-14T11:00:00+00:00",
            "worktree_dir": str(worktree), "dist_path": str(dist),
            "expires_at": "2026-12-14T11:30:00+00:00",
        }))

        class _Merged(GitSSHMergeDetector):
            def __init__(self):
                super().__init__({"web-console": "ssh://git@host/team/web.git"})

            def is_merged(self, **_kwargs):
                return {"merged": True, "source": "git_ssh"}

        runtime = DockerRuntimeDriver(cfg, ctx.instances, ctx.store,
                                      runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
        monitor = LaneMonitor(cfg, ctx.store, ctx.instances, runtime, NodeScheduler(cfg),
                              merge_detectors=[_Merged()], work_dir=self.root)
        outside = self.root / "outside-static"
        outside.mkdir()
        (outside / "index.html").write_text("protected", encoding="utf-8")
        ctx.instances.update(lambda d: d["frontend"]["feat"].update(dist_path=str(outside)))
        mismatch = monitor.run_once(now=now + timedelta(minutes=31))
        self.assertNotIn("frontend:web-console:feat", mismatch["reaped"])
        self.assertIn("feat", ctx.instances.read()["frontend"])
        self.assertTrue((outside / "index.html").exists())
        ctx.instances.update(lambda d: d["frontend"]["feat"].update(dist_path=str(dist)))
        moved = self.root / "custom-versions" / "feat-original"
        dist.rename(moved)
        dist.symlink_to(outside, target_is_directory=True)
        symlink_result = monitor.run_once(now=now + timedelta(minutes=32))
        self.assertNotIn("frontend:web-console:feat", symlink_result["reaped"])
        self.assertTrue((outside / "index.html").exists())
        dist.unlink()
        moved.rename(dist)
        with patch("lanebox.core.monitor.shutil.rmtree", side_effect=PermissionError("denied")):
            failed = monitor.run_once(now=now + timedelta(minutes=33))
        self.assertNotIn("frontend:web-console:feat", failed["reaped"])
        self.assertIn("feat", ctx.instances.read()["frontend"])
        self.assertTrue(dist.is_dir())
        audit = ctx.store.list_audit(limit=1)[0]
        self.assertEqual(audit["operator"], "system-merge-reaper")
        self.assertEqual(audit["result"], "failed")

    def test_artifact_gc_nacos_soak_and_runtime_hooks(self) -> None:
        # 1. prune_artifacts protects active paths
        art_root = self.root / "artifacts"
        svc_dir = art_root / "order-service"
        svc_dir.mkdir(parents=True)
        a1 = svc_dir / "a1.jar"
        a2 = svc_dir / "a2.jar"
        a3 = svc_dir / "a3.jar"
        for idx, p in enumerate((a1, a2, a3), start=1):
            p.write_bytes(b"x" * 2048)
            os.utime(p, (1000 + idx * 10, 1000 + idx * 10))
        gc_res = prune_artifacts(art_root, active_paths=[a1], max_per_service=1, max_total_mb=100)
        self.assertTrue(a1.exists())
        self.assertTrue(a3.exists())
        self.assertFalse(a2.exists())
        self.assertIn(str(a2.resolve()), gc_res["removed"])

        # 2. Nacos readiness check
        class _NacosHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                raw = json.dumps(
                    {
                        "hosts": [
                            {
                                "ip": "127.0.0.1",
                                "port": 18100,
                                "healthy": True,
                                "enabled": True,
                                "metadata": {"lane": "feat-nacos"},
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        nsrv = _Srv(("127.0.0.1", 0), _NacosHandler)
        threading.Thread(target=nsrv.serve_forever, daemon=True).start()
        try:
            nacos = NacosRegistryAdapter(server_addr=f"http://127.0.0.1:{nsrv.server_address[1]}", namespace="test")
            ok_n, msg_n = nacos.wait_instance_ready(
                service="order-service",
                ip="127.0.0.1",
                port=18100,
                tag="feat-nacos",
                timeout_sec=2.0,
                soak_sec=0.05,
            )
            self.assertTrue(ok_n, msg_n)
        finally:
            nsrv.shutdown()
            nsrv.server_close()

        # 3. Runtime driver --dns, --add-host, -v volumes, and ContainerHook
        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "rt-data")
        jar = self.root / "rt.jar"
        jar.write_bytes(b"jar")
        cmds: list[list[str]] = []

        class _Hook:
            name = "test-hook"

            def before_run(self, *, service, tag, node, cmd, env_vars):
                cmd.extend(["--label", f"lane={tag}"])
                env_vars["CUSTOM_HOOK_ENV"] = "yes"

        rt = DockerRuntimeDriver(
            cfg,
            ctx.instances,
            ctx.store,
            container_hooks=[_Hook()],
            runner=lambda c, **_kw: cmds.append(list(c)) or SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        ok_r, _ = rt.deploy_backend_container(
            service="order-service",
            tag="feat-rt",
            node=cfg.cluster.nodes[0],
            artifact_path=jar,
            host_port=18105,
            dns_servers=["127.0.0.1"],
            extra_hosts=["db.internal:10.0.0.5"],
            volumes=["/srv/cfg:/app/cfg:ro"],
            health_timeout=0,
        )
        self.assertTrue(ok_r)
        run_cmd = next(c for c in cmds if c[:2] == ["docker", "run"])
        joined = " ".join(run_cmd)
        self.assertIn("--dns 127.0.0.1", joined)
        self.assertIn("--add-host db.internal:10.0.0.5", joined)
        self.assertIn("-v /srv/cfg:/app/cfg:ro", joined)
        self.assertIn("--label lane=feat-rt", joined)
        self.assertIn("-e CUSTOM_HOOK_ENV=yes", joined)

    def test_job_logs_sse_streams_gc_api_mq_bridge_and_nginx_ext(self) -> None:
        # Mock RocketMQ HTTP bridge
        class _MqBridgeHandler(http.server.BaseHTTPRequestHandler):
            seen_replays: list[dict] = []

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                raw = json.dumps({"topics": ["ORDER_EVENT_TOPIC"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if self.path.endswith("/replay"):
                    self.__class__.seen_replays.append(body)
                    resp = {"msg_id": "new-msg-1", "status": "SENT"}
                else:
                    resp = {"messages": [{"msg_id": "m1", "topic": body.get("topic"), "body": "{}"}]}
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        mq_srv = _Srv(("127.0.0.1", 0), _MqBridgeHandler)
        threading.Thread(target=mq_srv.serve_forever, daemon=True).start()
        mq_port = mq_srv.server_address[1]

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "sse-data")
        ctx.cfg.adapters["rocketmq"] = {"enabled": True, "replay_api_url": f"http://127.0.0.1:{mq_port}"}

        # Disabled pipeline execution or quick synthetic job + persistent job log + log file
        assert ctx.pipeline is not None and ctx.job_logs_dir is not None and ctx.artifacts_root is not None
        ctx.pipeline._worker_fn = None
        _, sub = ctx.pipeline.submit(kind="backend", service="order-service", branch="feat/sse", operator="alice")
        jid = sub["job"]["job_id"]
        ctx.store.upsert_job(jid, status="succeeded", stage="done")
        ctx.job_logs_dir.mkdir(parents=True, exist_ok=True)
        (ctx.job_logs_dir / f"{jid}.log").write_text("[2026-12-13] stage=done Authorization: Bearer secret123456\n", encoding="utf-8")

        app_log = self.root / "app.log"
        app_log.write_text("INFO startup complete\n", encoding="utf-8")
        ctx.instances.update(
            lambda d: d["backend"].__setitem__(
                "order-service:feat-sse",
                {"service": "order-service", "tag": "feat-sse", "node_id": "node-1", "log_file": str(app_log)},
            )
        )

        # Create dummy artifact to test GC API
        stale_dir = ctx.artifacts_root / "order-service"
        stale_dir.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            f = stale_dir / f"old-{i}.jar"
            f.write_bytes(b"z" * 1024)
            os.utime(f, (2000 + i, 2000 + i))

        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        tok = "m7-adm"
        try:
            with patch.dict(os.environ, {"LANEBOX_ADMIN_TOKEN": tok, "LANEBOX_URL": base, "LANEBOX_TOKEN": tok}, clear=False):
                # 1. Job log endpoint + CLI
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/jobs/{jid}/log", headers={"Authorization": f"Bearer {tok}"}),
                    timeout=5,
                ) as rjl:
                    jl_body = json.loads(rjl.read().decode("utf-8"))
                self.assertIn("Bearer ***", jl_body["logs"])
                self.assertNotIn("secret123456", jl_body["logs"])
                self.assertEqual(lanectl.main(["job-log", "--job-id", jid, "--json"]), 0)

                # 2. SSE job stream & container log stream
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/jobs/{jid}/stream?max_wait=3", headers={"Authorization": f"Bearer {tok}"}),
                    timeout=5,
                ) as rsse:
                    self.assertIn("text/event-stream", rsse.headers.get("Content-Type", ""))
                    sse_txt = rsse.read().decode("utf-8")
                self.assertIn("event: log", sse_txt)
                self.assertIn("event: done", sse_txt)
                self.assertIn("succeeded", sse_txt)

                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/logs/order-service/feat-sse/stream?max_wait=1", headers={"Authorization": f"Bearer {tok}"}),
                    timeout=5,
                ) as rls:
                    ls_txt = rls.read().decode("utf-8")
                self.assertIn("event: log", ls_txt)
                self.assertIn("startup complete", ls_txt)
                self.assertIn("event: done", ls_txt)

                # 3. MQ Bridge API + audit
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/v1/mq/topics", headers={"Authorization": f"Bearer {tok}"}),
                    timeout=5,
                ) as rt:
                    self.assertEqual(json.loads(rt.read().decode("utf-8"))["topics"], ["ORDER_EVENT_TOPIC"])

                req_rep = urllib.request.Request(
                    f"{base}/api/v1/mq/replay",
                    data=json.dumps({"topic": "ORDER_EVENT_TOPIC", "tag": "feat-sse", "msg_id": "m1", "body": "{}"}).encode("utf-8"),
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_rep, timeout=5) as rr:
                    self.assertEqual(json.loads(rr.read().decode("utf-8"))["status"], "SENT")
                self.assertEqual(_MqBridgeHandler.seen_replays[0]["properties"]["X-Lane-Tag"], "feat-sse")
                self.assertTrue(any(a["action"] == "mq_replay" for a in ctx.store.list_audit(limit=20)))

                # 4. GC API + CLI
                self.assertEqual(lanectl.main(["gc", "--json"]), 0)
                self.assertEqual(len(list(stale_dir.iterdir())), 6)
                self.assertTrue(any(a["action"] == "artifact_gc" for a in ctx.store.list_audit(limit=20)))

            # 5. Render Nginx with extra_head_scripts, extra_body_scripts & extra_nginx_includes
            render_mod = _load_module("lanebox_render_nginx_m7", REPO_ROOT / "runtime" / "nginx" / "render_nginx.py")
            ng = render_mod.render_nginx_config(
                ctx.cfg,
                extra_head_scripts=["/__ext/auth-bridge.js"],
                extra_body_scripts=["/__ext/panel.js"],
                extra_nginx_includes=["/etc/lanebox/extra/*.conf"],
            )
            self.assertIn('<script src="/__ext/auth-bridge.js"></script></head>', ng)
            self.assertIn('<script src="/__ext/panel.js" defer></script></body>', ng)
            self.assertIn("include /etc/lanebox/extra/*.conf;", ng)
        finally:
            httpd.shutdown()
            httpd.server_close()
            mq_srv.shutdown()
            mq_srv.server_close()

    def test_v041_container_prefix_and_strangler_hooks(self) -> None:
        cfg = validate_config_dict(
            {
                "project": {"base_domain": "v41.example.test"},
                "cluster": {"container_prefix": "acme-gray"},
                "services": {"backend": {"order-service": {"repo_url": "https://github.com/example-org/order.git"}}},
            }
        )
        self.assertEqual(cfg.cluster.container_prefix, "acme-gray")
        with self.assertRaises(ValueError):
            validate_config_dict({"project": {"base_domain": "v41.example.test"}, "cluster": {"container_prefix": "INVALID!"}})

        ctx = build_context(REPO_ROOT / "lanebox.example.yaml", self.root / "v41-data")
        ctx.cfg = cfg
        seen_filters: list[list[str]] = []
        rt = DockerRuntimeDriver(
            cfg,
            ctx.instances,
            ctx.store,
            runner=lambda cmd, **_kw: seen_filters.append(list(cmd)) or SimpleNamespace(returncode=0, stdout="c1\nc2\n", stderr=""),
        )
        self.assertEqual(rt.container_name("order-service", "feat-1"), "acme-gray-order-service-feat-1")
        snap = NodeScheduler(cfg).probe_node(cfg.cluster.nodes[0] if cfg.cluster.nodes else replace(load_config(REPO_ROOT / "lanebox.example.yaml").cluster.nodes[0]), runtime=rt)
        self.assertEqual(snap["container_count"], 2)
        self.assertTrue(any("name=^acme-gray-" in cmd for cmd in seen_filters), seen_filters)

        # Register Strangler-Fig migration hooks
        assert ctx.plugin_registry is not None
        startup_called = [False]
        ctx.plugin_registry.register_startup_hook(lambda _c: startup_called.__setitem__(0, True))
        ctx.plugin_registry.register_http_override(
            lambda m, p: m == "GET" and p == "/",
            lambda h, _m, _c: h._send_json(200, {"legacy_root": True}),
        )

        def _fallback(h, m, _c) -> bool:
            if m == "GET" and h.path == "/legacy/extra":
                h._send_json(200, {"legacy_fallback": True})
                return True
            return False

        ctx.plugin_registry.register_http_fallback(_fallback)
        ctx.plugin_registry.register_deploy_executor(lambda job, _wk: {"ok": True, "delegated": job["job_id"]})

        for fn in ctx.plugin_registry.startup_hooks:
            fn(ctx)
        self.assertTrue(startup_called[0])

        wk = DeployWorker(
            cfg,
            ctx.store,
            ctx.instances,
            rt,
            NodeScheduler(cfg),
            workspace_root=self.root / "ws-v41",
            plugin_registry=ctx.plugin_registry,
            health_timeout=0,
        )
        self.assertEqual(wk.execute({"job_id": "job-delegated-1"}), {"ok": True, "delegated": "job-delegated-1"})

        httpd = create_http_server(ctx, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"{base}/", timeout=5) as r_root:
                self.assertTrue(json.loads(r_root.read().decode("utf-8"))["legacy_root"])
            with urllib.request.urlopen(f"{base}/lanebox", timeout=5) as r_lb:
                self.assertIn("LaneBox Control Plane", r_lb.read().decode("utf-8"))
            with urllib.request.urlopen(f"{base}/legacy/extra", timeout=5) as r_fb:
                self.assertTrue(json.loads(r_fb.read().decode("utf-8"))["legacy_fallback"])
        finally:
            httpd.shutdown()
            httpd.server_close()
