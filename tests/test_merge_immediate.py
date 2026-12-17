"""Zero-grace service-scoped reaping and deployment race regression tests."""

from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lanebox.app import build_context
from lanebox.config import validate_config_dict
from lanebox.core.monitor import LaneMonitor
from lanebox.core.runtime_driver import DockerRuntimeDriver
from lanebox.plugins.vcs import GitSSHMergeDetector


class ImmediateMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lanebox-immediate-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wt = self.root / "source"
        self.wt.mkdir()
        for args in (("init",), ("config", "user.name", "Test"),
                     ("config", "user.email", "test@example.test"),
                     ("-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "deployed")):
            subprocess.run(["git", "-C", str(self.wt), *args], capture_output=True, check=True)
        self.sha = subprocess.check_output(["git", "-C", str(self.wt), "rev-parse", "HEAD"], text=True).strip()
        self.cfg = validate_config_dict({
            "project": {"base_domain": "lane.example.test"},
            "cluster": {"auto_teardown_merged": True, "merged_grace_minutes": 0},
            "services": {
                "backend": {"orders": {"repo_url": "ssh://git@host.example.test/team/orders.git"}},
                "frontend": {"web": {"repo_url": "ssh://git@host.example.test/team/web.git",
                                     "frontend_versions_root": str(self.root / "versions")}},
            },
        })
        self.ctx = build_context(Path(__file__).resolve().parents[1] / "lanebox.example.yaml", self.root / "data")
        self.commands = []
        self.removal_returncode = 0

        def runner(command, **kwargs):
            self.commands.append(command)
            return SimpleNamespace(returncode=self.removal_returncode, stdout="", stderr="")

        self.runtime = DockerRuntimeDriver(self.cfg, self.ctx.instances, self.ctx.store, runner=runner)
        self.outcome = True
        self.on_detect = lambda **kwargs: None
        outer = self

        class Detector(GitSSHMergeDetector):
            def __init__(self):
                super().__init__({})

            def is_merged(self, **kwargs):
                outer.on_detect(**kwargs)
                if isinstance(outer.outcome, Exception):
                    raise outer.outcome
                merged = outer.outcome(**kwargs) if callable(outer.outcome) else outer.outcome
                return {"merged": merged, "source": "git_ssh"}

        self.monitor = LaneMonitor(self.cfg, self.ctx.store, self.ctx.instances, self.runtime,
                                   SimpleNamespace(probe_all_nodes=lambda *_a, **_kw: {}),
                                   merge_detectors=[Detector()], work_dir=self.root)
        self.now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)

    def add(self, kind, tag="feat", service=None):
        service = service or ("orders" if kind == "backend" else "web")
        meta = dict(service=service, tag=tag, branch="feature", deployed_commit_sha=self.sha,
                    commit=self.sha[:8], deployed_at="2026-12-16T11:00:00+00:00", deployment_id="job-old",
                    worktree_dir=str(self.wt), expires_at="2099-01-01T00:00:00+00:00")
        if kind == "frontend":
            dist = self.root / "versions" / tag
            dist.mkdir(parents=True, exist_ok=True)
            (dist / "index.html").write_text("app")
            meta["dist_path"] = str(dist)
        key = f"{service}:{tag}" if kind == "backend" else tag
        self.ctx.instances.update(lambda d: d[kind].__setitem__(key, meta))
        return key, meta

    def sweep(self):
        return self.monitor.run_once(now=self.now)["reaped"]

    def test_frontend_and_backend_reap_in_first_sweep_and_audit_once(self):
        self.add("backend")
        self.add("frontend")
        self.assertEqual(set(self.sweep()), {"orders:feat", "frontend:web:feat"})
        self.assertFalse((self.root / "versions/feat").exists())
        self.assertEqual(self.ctx.instances.read(), {"backend": {}, "frontend": {}})
        audits = self.ctx.store.list_audit(limit=100)
        self.assertEqual({a["action"] for a in audits}, {"service_teardown", "frontend_merge_teardown"})
        self.assertEqual(len(audits), 2)
        self.assertTrue(all(self.sha in a["detail"] for a in audits))
        self.assertEqual(self.sweep(), [])
        self.assertEqual(len(self.ctx.store.list_audit(limit=100)), 2)
        self.assertEqual(len([c for c in self.commands if c[:3] == ["docker", "rm", "-f"]]), 1)

    def test_unmerged_errors_and_unknown_sha_preserve_both_despite_zero_behind(self):
        for kind in ("backend", "frontend"):
            self.add(kind)
        for result in (False, OSError("unavailable")):
            self.outcome = result
            self.assertEqual(self.sweep(), [])
            self.assertIn("orders:feat", self.ctx.instances.read()["backend"])
            self.assertTrue((self.root / "versions/feat/index.html").exists())
        # The real SSH detector refuses missing SHA before making any network call.
        self.ctx.instances.update(lambda d: [m.update(deployed_commit_sha="", behind_master_count=0)
                                            for group in d.values() for m in group.values()])
        self.monitor.merge_detectors = [GitSSHMergeDetector({})]
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.ctx.store.list_audit(), [])

    def test_baseline_is_protected_for_both_kinds(self):
        self.add("backend", "baseline")
        self.add("frontend", "baseline")
        self.assertEqual(self.sweep(), [])
        self.assertIn("orders:baseline", self.ctx.instances.read()["backend"])
        self.assertTrue((self.root / "versions/baseline/index.html").exists())

    def test_mixed_lane_keeps_other_unmerged_services_in_both_directions(self):
        self.add("backend", "front-only")
        self.add("frontend", "front-only")
        self.add("backend", "back-only")
        self.add("frontend", "back-only")
        self.add("backend", "back-only", service="billing")
        self.outcome = lambda **k: ((k["service"] == "web" and "front-only" in k["branch"])
                                   or (k["service"] == "orders" and "back-only" in k["branch"]))
        self.ctx.instances.update(lambda d: [m.update(branch=m["tag"])
                                            for group in d.values() for m in group.values()])
        self.assertEqual(set(self.sweep()), {"frontend:web:front-only", "orders:back-only"})
        doc = self.ctx.instances.read()
        self.assertIn("orders:front-only", doc["backend"])
        self.assertIn("billing:back-only", doc["backend"])
        self.assertIn("back-only", doc["frontend"])

    def test_running_and_queued_jobs_protect_both_kinds(self):
        for kind in ("backend", "frontend"):
            self.add(kind)
        for status in ("queued", "running"):
            for kind in ("backend", "frontend"):
                self.ctx.store.upsert_job("active-" + kind, kind=kind,
                                          service="orders" if kind == "backend" else "web",
                                          tag="feat", status=status)
            self.assertEqual(self.sweep(), [])
        self.assertTrue(self.ctx.instances.read()["backend"])
        self.assertTrue((self.root / "versions/feat").exists())
        self.assertEqual(self.ctx.store.list_audit(), [])

    def test_backend_cleanup_holds_job_and_instance_locks_through_docker_remove(self):
        self.add("backend")
        observed = []

        def runner(command, **kwargs):
            if command[:3] == ["docker", "rm", "-f"]:
                observed.append((self.ctx.store._lock._is_owned(), self.ctx.instances._lock.locked()))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.runtime._runner = runner
        original_delete = self.ctx.store.delete_xxl_executor
        registration_guard = []

        def delete_registration(*args):
            registration_guard.append(self.ctx.store._lock._is_owned())
            return original_delete(*args)

        with patch.object(self.ctx.store, "delete_xxl_executor", side_effect=delete_registration):
            self.assertEqual(self.sweep(), ["orders:feat"])
        self.assertEqual(observed, [(True, True)])
        self.assertEqual(registration_guard, [True])

    def test_frontend_active_job_and_expired_ttl_cannot_bypass_merge_guard(self):
        self.add("frontend")
        self.ctx.instances.update(lambda d: d["frontend"]["feat"].update(expires_at="2026-01-01T00:00:00+00:00"))
        self.ctx.store.upsert_job("active-web", kind="frontend", service="web", tag="feat", status="queued")
        self.assertEqual(self.sweep(), [])
        self.assertIn("feat", self.ctx.instances.read()["frontend"])
        self.assertTrue((self.root / "versions/feat").exists())
        self.assertEqual(self.ctx.store.list_audit(), [])

    def test_same_sha_redeploy_during_detection_is_preserved_for_both_kinds(self):
        self.add("backend")
        self.add("frontend")

        def redeploy(**kwargs):
            kind, key = ("backend", "orders:feat") if kwargs["service"] == "orders" else ("frontend", "feat")
            # Same SHA and timestamp still has a new deployment identity.
            self.ctx.instances.update(lambda d: d[kind][key].update(deployment_id="job-new"))

        self.on_detect = redeploy
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.ctx.instances.read()["backend"]["orders:feat"]["deployment_id"], "job-new")
        self.assertTrue((self.root / "versions/feat").exists())

    def test_job_and_identity_changes_at_cleanup_boundary_are_fenced(self):
        key, meta = self.add("backend")
        # Race after the monitor's re-read, before entering the runtime's atomic guard.
        original = self.ctx.store.run_if_no_active_job

        def start_job(**kwargs):
            self.ctx.store.upsert_job("new-deploy", kind="backend", service="orders", tag="feat", status="queued")
            return original(**kwargs)

        with patch.object(self.ctx.store, "run_if_no_active_job", side_effect=start_job):
            self.assertEqual(self.sweep(), [])
        self.assertIn(key, self.ctx.instances.read()["backend"])
        self.assertFalse(any(c[:3] == ["docker", "rm", "-f"] for c in self.commands))
        self.ctx.store.upsert_job("new-deploy", kind="backend", service="orders", tag="feat", status="succeeded")
        self.ctx.instances.update(lambda d: d["backend"][key].update(container_name="replacement"))
        status, _ = self.runtime.teardown_service("orders", "feat", expected_metadata=meta)
        self.assertEqual(status, 409)
        self.assertIn(key, self.ctx.instances.read()["backend"])

    def test_frontend_head_change_at_cleanup_boundary_is_preserved(self):
        self.add("frontend")
        original = self.ctx.store.run_if_no_active_job

        def change_checkout(**kwargs):
            subprocess.run(["git", "-C", str(self.wt), "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "new"],
                           check=True, capture_output=True)
            return original(**kwargs)

        with patch.object(self.ctx.store, "run_if_no_active_job", side_effect=change_checkout):
            self.assertEqual(self.sweep(), [])
        self.assertIn("feat", self.ctx.instances.read()["frontend"])
        self.assertTrue((self.root / "versions/feat").exists())

    def test_failed_backend_removal_preserves_registration_and_audits_failure(self):
        self.add("backend")
        self.removal_returncode = 1
        self.assertEqual(self.sweep(), [])
        self.assertIn("orders:feat", self.ctx.instances.read()["backend"])
        self.assertEqual(self.ctx.store.list_audit(limit=1)[0]["result"], "failed")

    def test_dry_run_preserves_both_on_first_positive_detection(self):
        self.add("backend")
        self.add("frontend")
        self.monitor.merge_dry_run = True
        self.assertEqual(self.sweep(), [])
        self.assertIn("orders:feat", self.ctx.instances.read()["backend"])
        self.assertTrue((self.root / "versions/feat").exists())
        self.assertEqual(self.ctx.store.list_audit(), [])

    def test_zero_grace_ignores_old_or_future_confirmation_timestamps(self):
        self.add("backend")
        self.add("frontend")
        self.ctx.instances.update(lambda d: d["frontend"]["feat"].update(
            merged_detected_at="2099-01-01T00:00:00+00:00",
            merged_detected_deployment_id=f"web:feat:{self.sha}:job-old"))
        self.ctx.instances.update(lambda d: d["backend"]["orders:feat"].update(
            merged_detected_at="2099-01-01T00:00:00+00:00",
            merged_detected_deployment_id=f"{self.sha}:2026-12-16T11:00:00+00:00"))
        self.assertEqual(set(self.sweep()), {"orders:feat", "frontend:web:feat"})


if __name__ == "__main__":
    unittest.main()
