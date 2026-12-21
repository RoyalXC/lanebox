"""Concrete Git -> Build -> Container/Static deployment worker for `DeployPipeline`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import subprocess
import threading
import os
from typing import Any, Callable

from ..config import LaneBoxConfig, default_xmx_for_service
from ..plugins.builders.custom_shell import CustomShellBuildRunner
from ..plugins.builders.fast_patch import FastPatchBuildRunner
from ..plugins.builders.maven import MavenBuildRunner
from ..plugins.builders.node_pnpm import PnpmBuildRunner
from ..plugins.registries.nacos import NacosRegistryAdapter
from ..plugins.registry import PluginRegistry
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore, now_iso
from .git_inspector import count_commits_behind, detect_sql_changes, normalize_tag
from .frontend_paths import frontend_version_path
from .runtime_driver import DockerRuntimeDriver
from .scheduler import NodeScheduler

BRANCH_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
PROTECTED_BRANCHES = frozenset({"main", "master"})


def validate_branch_name(branch: str, *, allow_main: bool = False) -> tuple[bool, str]:
    """Validate branch ref syntax and prevent accidental ordinary deploys from main/master."""
    b = str(branch or "").strip()
    if not b or not BRANCH_SAFE_RE.fullmatch(b) or ".." in b or "//" in b or b.endswith(("/", ".")):
        return False, f"invalid git branch: {branch!r}"
    if not allow_main and b.lower() in PROTECTED_BRANCHES:
        return False, f"protected branch {b!r} cannot be deployed without allow_main=true"
    return True, ""


class DeployWorker:
    """Executes end-to-end Git checkout, incremental Maven/pnpm build, scheduling, and startup."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        store: SQLiteStore,
        instances: InstancesRepo,
        runtime: DockerRuntimeDriver,
        scheduler: NodeScheduler,
        *,
        workspace_root: Path,
        control_port: int = 18099,
        plugin_registry: PluginRegistry | None = None,
        job_logs_dir: Path | None = None,
        nacos: NacosRegistryAdapter | None = None,
        cmd_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        health_timeout: int = 30,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.instances = instances
        self.runtime = runtime
        self.scheduler = scheduler
        self.workspace_root = workspace_root.expanduser().resolve()
        self.control_port = int(control_port)
        self.plugin_registry = plugin_registry
        self.job_logs_dir = job_logs_dir.expanduser().resolve() if job_logs_dir is not None else None
        self.nacos = nacos
        self._cmd_runner = cmd_runner
        self.health_timeout = int(health_timeout)
        self._deploy_locks_guard = threading.Lock()
        self._deploy_locks: dict[tuple[str, str, str], tuple[threading.Lock, int]] = {}

    def _log_job(self, job_id: str, message: str) -> None:
        if self.job_logs_dir is None:
            return
        self.job_logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        log_path = self.job_logs_dir / f"{job_id}.log"
        lines = [f"[{ts}] {ln}" for ln in str(message or "").splitlines() if ln.strip()] or [f"[{ts}] "]
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def _run_git(self, args: list[str], *, cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        cmd = ["git"]
        if cwd is not None:
            cmd.extend(["-C", str(cwd)])
        cmd.extend(args)
        return self._cmd_runner(cmd, capture_output=True, text=True, timeout=timeout, check=False)

    def _sync_worktree(self, repo_url: str, service: str, branch: str, tag: str) -> tuple[bool, dict[str, Any]]:
        url = str(repo_url or "").strip()
        if not url or url.startswith("-"):
            return False, {"error": f"invalid repo_url for {service}"}
        wt_dir = (self.workspace_root / "worktrees" / service / tag).resolve()
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        changed_files: list[str] = []

        if (wt_dir / ".git").exists():
            self._run_git(["remote", "set-url", "origin", url], cwd=wt_dir, timeout=15)
            fetch_proc = self._run_git(["fetch", "--prune", "origin", branch], cwd=wt_dir, timeout=120)
            if fetch_proc.returncode != 0:
                return False, {"error": f"git fetch failed: {(fetch_proc.stderr or fetch_proc.stdout).strip()[:300]}"}
            diff_proc = self._run_git(["diff", "--name-only", "HEAD", "FETCH_HEAD"], cwd=wt_dir, timeout=20)
            if diff_proc.returncode == 0:
                changed_files = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]
            reset_proc = self._run_git(["reset", "--hard", "FETCH_HEAD"], cwd=wt_dir, timeout=30)
            if reset_proc.returncode != 0:
                return False, {"error": f"git reset failed: {(reset_proc.stderr or reset_proc.stdout).strip()[:300]}"}
        else:
            if wt_dir.exists():
                shutil.rmtree(wt_dir, ignore_errors=True)
            clone_proc = self._run_git(["clone", "--branch", branch, "--single-branch", url, str(wt_dir)], timeout=180)
            if clone_proc.returncode != 0:
                return False, {"error": f"git clone failed: {(clone_proc.stderr or clone_proc.stdout).strip()[:300]}"}
            changed_files = ["pom.xml"]

        sha_proc = self._run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=wt_dir, timeout=10)
        if sha_proc.returncode != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", sha_proc.stdout.strip()):
            return False, {"error": "could not verify full worktree commit SHA"}
        deployed_commit_sha = sha_proc.stdout.strip().lower()
        short_sha_proc = self._run_git(["rev-parse", "--short", "HEAD"], cwd=wt_dir, timeout=10)
        if short_sha_proc.returncode != 0 or not short_sha_proc.stdout.strip():
            return False, {"error": "could not resolve short worktree commit SHA"}
        commit_sha = short_sha_proc.stdout.strip()
        sql_changes = detect_sql_changes(
            wt_dir,
            target_commit="HEAD",
            patterns=self.cfg.cluster.sql_change_patterns,
        )
        behind_commits = count_commits_behind(wt_dir, target_ref="HEAD")
        return True, {
            "worktree_dir": wt_dir,
            "commit_sha": commit_sha,
            "deployed_commit_sha": deployed_commit_sha,
            "changed_files": changed_files,
            "sql_changes": sql_changes,
            "behind_base_commits": behind_commits,
        }

    def _allocate_host_port(self, service: str, tag: str, node_id: str) -> int:
        inst = self.instances.read()
        backend = inst.get("backend") or {}
        existing = backend.get(f"{service}:{tag}")
        if isinstance(existing, dict) and existing.get("node_id") == node_id:
            prev = int(existing.get("http_port") or 0)
            if 1024 <= prev <= 65535:
                return prev
        used = {
            int(m.get("http_port") or 0)
            for m in backend.values()
            if isinstance(m, dict) and (m.get("node_id") or "node-1") == node_id
        }
        for port in range(18100, 20000):
            if port not in used:
                return port
        raise RuntimeError(f"no free host port on node {node_id} in 18100..19999")

    def execute(self, job: dict[str, Any]) -> dict[str, Any]:
        """Serialize deployments that share a service/tag worktree and output directory."""
        kind = str(job.get("kind") or "backend")
        service = str(job.get("service") or "")
        raw_tag = str(job.get("tag") or job.get("branch") or "")
        try:
            tag = normalize_tag(raw_tag)
        except ValueError:
            tag = raw_tag
        key = (kind, service, tag)
        with self._deploy_locks_guard:
            entry = self._deploy_locks.get(key)
            deploy_lock, users = entry if entry is not None else (threading.Lock(), 0)
            self._deploy_locks[key] = (deploy_lock, users + 1)
        deploy_lock.acquire()
        try:
            return self._execute_locked(job)
        finally:
            deploy_lock.release()
            with self._deploy_locks_guard:
                current_lock, users = self._deploy_locks[key]
                if users == 1:
                    self._deploy_locks.pop(key, None)
                else:
                    self._deploy_locks[key] = (current_lock, users - 1)

    def _execute_locked(self, job: dict[str, Any]) -> dict[str, Any]:
        """Run one queued deploy job synchronously inside a worker thread."""
        if self.plugin_registry is not None and self.plugin_registry.deploy_executor is not None:
            return self.plugin_registry.deploy_executor(job, self)
        job_id = str(job["job_id"])
        kind = str(job.get("kind") or "backend")
        service = str(job.get("service") or "")
        branch = str(job.get("branch") or "")
        raw_tag = str(job.get("tag") or "")
        operator = str(job.get("operator") or "unknown")
        preferred_node = str(job.get("node_id") or "")
        force_clean = bool(job.get("force_clean", False))
        force_mem = bool(job.get("force_mem", False))
        allow_main = bool(job.get("allow_main", False))
        allow_baseline = bool(job.get("allow_baseline", False)) and kind == "frontend"

        ok_branch, err_branch = validate_branch_name(branch, allow_main=allow_main)
        if not ok_branch:
            return {"ok": False, "stage": "git_sync", "failure_summary": err_branch}

        try:
            tag = normalize_tag(raw_tag or branch)
        except ValueError as exc:
            return {"ok": False, "stage": "git_sync", "failure_summary": str(exc)}
        if tag == "baseline" and not allow_baseline:
            return {"ok": False, "stage": "git_sync", "failure_summary": "tag 'baseline' is protected"}

        if kind == "backend":
            svc_cfg = self.cfg.backend_services.get(service)
            if svc_cfg is None:
                return {"ok": False, "stage": "git_sync", "failure_summary": f"unknown backend service: {service}"}
            repo_url = svc_cfg.repo_url
        else:
            fe_cfg = self.cfg.frontend_services.get(service)
            if fe_cfg is None:
                return {"ok": False, "stage": "git_sync", "failure_summary": f"unknown frontend service: {service}"}
            repo_url = fe_cfg.repo_url

        self.store.upsert_job(job_id, status="running", stage="git_sync")
        self._log_job(job_id, f"stage=git_sync service={service} branch={branch} tag={tag}")
        ok_git, git_info = self._sync_worktree(repo_url, service, branch, tag)
        if not ok_git:
            self._log_job(job_id, f"error=git_sync_failed detail={git_info['error']}")
            return {"ok": False, "stage": "git_sync", "failure_summary": git_info["error"]}

        wt_dir: Path = git_info["worktree_dir"]
        commit_sha: str = git_info["commit_sha"]
        deployed_commit_sha: str = git_info["deployed_commit_sha"]
        changed_files: list[str] = git_info["changed_files"]
        sql_changes: list[str] = git_info["sql_changes"]
        behind_base_commits: int = int(git_info.get("behind_base_commits") or 0)

        self.store.upsert_job(job_id, status="running", stage="building", commit_sha=commit_sha)
        self._log_job(job_id, f"stage=building commit={commit_sha} changed_files={len(changed_files)}")
        expires_at = (datetime.now(timezone.utc) + timedelta(days=self.cfg.project.ttl_days)).isoformat(timespec="seconds")

        if kind == "frontend":
            fe_cfg = self.cfg.frontend_services[service]
            inst = self.instances.read()
            prev_fe = (inst.get("frontend") or {}).get(tag) or {}
            prev_hash = str((prev_fe if isinstance(prev_fe, dict) else {}).get("lockfile_hash") or "")
            if fe_cfg.builder == "custom_shell":
                crunner = CustomShellBuildRunner(command="npm run build", runner=self._cmd_runner)
                bres = crunner.build(service=service, branch=branch, workspace_dir=str(wt_dir), tag=tag, force_clean=force_clean)
            else:
                pbr = PnpmBuildRunner(runner=self._cmd_runner)
                bres = pbr.build(
                    service=service,
                    branch=branch,
                    workspace_dir=str(wt_dir),
                    force_clean=force_clean,
                    prev_hash=prev_hash,
                )
            if not bres.get("ok"):
                return {
                    "ok": False,
                    "stage": "building",
                    "failure_summary": str(bres.get("output_tail") or bres.get("stderr_tail") or "frontend build failed")[-400:],
                }
            head_after_build = self._run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=wt_dir, timeout=10)
            if head_after_build.returncode != 0 or head_after_build.stdout.strip().lower() != deployed_commit_sha:
                return {"ok": False, "stage": "building", "failure_summary": "frontend worktree changed during build"}

            src_dist = Path(str(bres["artifact_path"] or (wt_dir / "dist")))
            stage_dist: Path | None = None
            backup_dist: Path | None = None
            moved_previous = False
            switched = False
            try:
                dest_dist = frontend_version_path(self.workspace_root, fe_cfg, tag, allow_baseline=allow_baseline)
                dest_dist.parent.mkdir(parents=True, exist_ok=True)
                if dest_dist.is_symlink():
                    return {"ok": False, "stage": "building", "failure_summary": "frontend output path is a symlink"}
                dest_dist.resolve().relative_to(dest_dist.parent.resolve())
                if dest_dist.exists():
                    if not dest_dist.is_dir():
                        return {"ok": False, "stage": "building", "failure_summary": "frontend output path is not a directory"}
                if not src_dist.is_dir():
                    return {"ok": False, "stage": "building", "failure_summary": "frontend build output directory is missing"}
                stage_dist = dest_dist.parent / f".{dest_dist.name}.{job_id}.stage"
                backup_dist = dest_dist.parent / f".{dest_dist.name}.{job_id}.backup"
                if stage_dist.exists() or backup_dist.exists():
                    return {"ok": False, "stage": "building", "failure_summary": "frontend publish temporary path already exists"}
                shutil.copytree(src_dist, stage_dist)
                if not any(stage_dist.iterdir()):
                    raise OSError("frontend build output is empty")
                if dest_dist.exists():
                    os.replace(dest_dist, backup_dist)
                    moved_previous = True
                os.replace(stage_dist, dest_dist)
                switched = True
            except (OSError, ValueError) as exc:
                if switched and dest_dist.exists():
                    shutil.rmtree(dest_dist)
                if moved_previous and backup_dist is not None and backup_dist.exists():
                    os.replace(backup_dist, dest_dist)
                if stage_dist is not None and stage_dist.exists():
                    shutil.rmtree(stage_dist, ignore_errors=True)
                return {"ok": False, "stage": "building", "failure_summary": f"frontend output update failed: {type(exc).__name__}"}

            def _save_fe(doc: dict[str, Any]) -> None:
                doc.setdefault("frontend", {})[tag] = {
                    "service": service,
                    "tag": tag,
                    "branch": branch,
                    "commit": commit_sha,
                    "deployed_commit_sha": deployed_commit_sha,
                    "deployment_id": job_id,
                    "operator": operator,
                    "dist_path": str(dest_dist),
                    "worktree_dir": str(wt_dir),
                    "lockfile_hash": str(bres.get("lockfile_hash") or ""),
                    "behind_base_commits": behind_base_commits,
                    "deployed_at": now_iso(),
                    "expires_at": expires_at,
                }

            try:
                self.instances.update(_save_fe)
            except Exception:
                if switched and dest_dist.exists():
                    shutil.rmtree(dest_dist)
                if moved_previous and backup_dist is not None and backup_dist.exists():
                    os.replace(backup_dist, dest_dist)
                raise
            if moved_previous and backup_dist is not None:
                shutil.rmtree(backup_dist)
            self.store.record_audit(operator, "deploy_ready", target=service, tag=tag, detail=f"frontend commit={commit_sha}")
            self._log_job(job_id, f"stage=done frontend_dist={dest_dist}")
            return {"ok": True, "commit_sha": commit_sha, "artifact_path": str(dest_dist)}

        # Backend build (custom plugin, custom_shell, fast_patch, or Maven) + schedule + container start
        svc_cfg = self.cfg.backend_services[service]
        plugin_builder = self.plugin_registry.builders.get(svc_cfg.builder) if self.plugin_registry else None
        if plugin_builder is not None:
            runner_obj = (
                plugin_builder
                if callable(getattr(plugin_builder, "build", None))
                else plugin_builder(build_args=svc_cfg.build_args, runner=self._cmd_runner)
            )
            bres = runner_obj.build(
                service=service,
                branch=branch,
                workspace_dir=str(wt_dir),
                force_clean=force_clean,
            )
        elif svc_cfg.builder == "custom_shell":
            crunner = CustomShellBuildRunner(command=svc_cfg.build_args, runner=self._cmd_runner)
            bres = crunner.build(service=service, branch=branch, workspace_dir=str(wt_dir), tag=tag, force_clean=force_clean)
        elif svc_cfg.builder == "maven_fast_patch" or (svc_cfg.builder == "maven_jar" and svc_cfg.fast_patch):
            inst_snap = self.instances.read()
            prev_be = (inst_snap.get("backend") or {}).get(f"{service}:{tag}")
            prior_art = (
                str(prev_be.get("artifact_path") or "")
                if isinstance(prev_be, dict)
                else ""
            ) or str(job.get("base_jar") or "")
            patched_out = self.workspace_root / "artifacts" / service / f"{tag}-{commit_sha}.jar"
            fp_runner = FastPatchBuildRunner(build_args=svc_cfg.build_args, runner=self._cmd_runner)
            bres = fp_runner.build(
                service=service,
                branch=branch,
                workspace_dir=str(wt_dir),
                tag=tag,
                base_jar=prior_art or None,
                output_jar=patched_out,
                changed_files=changed_files,
                force_clean=force_clean,
            )
        else:
            mvn = MavenBuildRunner(build_args=svc_cfg.build_args, runner=self._cmd_runner)
            bres = mvn.build(
                service=service,
                branch=branch,
                workspace_dir=str(wt_dir),
                force_clean=force_clean,
                changed_files=changed_files,
            )
        build_tail = bres.get("stdout_tail") or bres.get("stderr_tail") or ""
        if build_tail:
            self._log_job(job_id, str(build_tail)[-1200:])
        if not bres.get("ok") or not bres.get("artifact_path"):
            detail = bres.get("stderr_tail") or bres.get("stdout_tail") or bres.get("error") or "build produced no artifact"
            self._log_job(job_id, f"error=build_failed detail={str(detail)[-400:]}")
            return {"ok": False, "stage": "building", "failure_summary": str(detail)[-400:]}

        art_path = Path(str(bres["artifact_path"])).resolve()
        self.store.upsert_job(job_id, status="running", stage="starting", commit_sha=commit_sha)
        self._log_job(job_id, f"stage=starting artifact={art_path} builder_mode={bres.get('mode', bres.get('builder', ''))}")

        probes = self.scheduler.probe_all_nodes(self.runtime) if hasattr(self.scheduler, "probe_all_nodes") else {}
        node, sched_err = self.scheduler.select_node(probes, preferred_node=preferred_node, force=force_mem)
        if node is None:
            return {"ok": False, "stage": "starting", "failure_summary": f"scheduling blocked: {sched_err}"}

        host_port = self._allocate_host_port(service, tag, node.id)
        xmx = str(job.get("jvm_xmx") or "").strip() or default_xmx_for_service(self.cfg, service)

        control_host = "host.docker.internal" if svc_cfg.network_mode == "bridge" and node.mode != "ssh" else "127.0.0.1"
        env_vars: dict[str, str] = dict(svc_cfg.env)
        env_vars["LANEBOX_CONTROL_URL"] = f"http://{control_host}:{self.control_port}"
        cp_cfg = self.cfg.adapters.get("config_proxy") or {}
        if cp_cfg.get("enabled"):
            env_vars["SPRING_CLOUD_CONFIG_URI"] = f"http://{control_host}:{self.control_port}/internal/config-proxy/{service}/{tag}"
        xxl_cfg = self.cfg.adapters.get("xxl_job") or {}
        if xxl_cfg.get("enabled") or "xxl_job" in svc_cfg.plugins:
            env_vars["XXL_JOB_ADMIN_ADDRESSES"] = f"http://{control_host}:{self.control_port}/internal/xxl-proxy/{service}/{tag}"

        java_flags: list[str] = []
        nacos_cfg = self.cfg.adapters.get("nacos") or {}
        if nacos_cfg.get("enabled"):
            nacos = NacosRegistryAdapter(
                server_addr=str(nacos_cfg.get("server_addr") or ""),
                namespace=str(nacos_cfg.get("namespace") or ""),
                lane_header=self.cfg.routing.lane_header,
            )
            java_flags.extend(nacos.build_jvm_flags(service=service, tag=tag))

        ok_start, start_info = self.runtime.deploy_backend_container(
            service=service,
            tag=tag,
            node=node,
            artifact_path=art_path,
            host_port=host_port,
            container_port=svc_cfg.container_port,
            jvm_xmx=xmx,
            env_vars=env_vars,
            java_opts_extra=java_flags,
            image=svc_cfg.docker_image,
            network_mode=svc_cfg.network_mode,
            dns_servers=self.cfg.cluster.dns_servers,
            extra_hosts=self.cfg.cluster.extra_hosts,
            volumes=svc_cfg.volumes,
            health_path=svc_cfg.health_path,
            health_timeout=self.health_timeout,
        )
        if not ok_start:
            self._log_job(job_id, f"error=container_start_failed detail={start_info.get('error')}")
            return {"ok": False, "stage": "starting", "failure_summary": str(start_info.get("error") or "container failed")}

        if self.nacos is not None and self.cfg.cluster.nacos_verify_soak_sec > 0:
            probe_host = "127.0.0.1" if node.ip in ("", "127.0.0.1", "localhost") else node.ip
            self._log_job(job_id, f"stage=nacos_verify service={service} target={probe_host}:{host_port}")
            ok_nacos, nacos_msg = self.nacos.wait_instance_ready(
                service=service,
                ip=probe_host,
                port=host_port,
                tag=tag,
                timeout_sec=max(5.0, float(self.health_timeout or 15)),
                soak_sec=self.cfg.cluster.nacos_verify_soak_sec,
            )
            if not ok_nacos:
                self._log_job(job_id, f"error=nacos_verify_failed detail={nacos_msg}")
                return {"ok": False, "stage": "starting", "failure_summary": f"nacos readiness check failed: {nacos_msg}"}

        def _save_be(doc: dict[str, Any]) -> None:
            doc.setdefault("backend", {})[f"{service}:{tag}"] = {
                "service": service,
                "tag": tag,
                "branch": branch,
                "commit": commit_sha,
                "deployed_commit_sha": deployed_commit_sha,
                "operator": operator,
                "jvm_xmx": xmx,
                "node_id": node.id,
                "http_port": host_port,
                "container_name": str(start_info.get("container_name") or self.runtime.container_name(service, tag)),
                "container_status": "Up (healthy)",
                "artifact_path": str(art_path),
                "worktree_dir": str(wt_dir),
                "sql_changes": sql_changes,
                "behind_base_commits": behind_base_commits,
                "deployed_at": now_iso(),
                "expires_at": expires_at,
            }

        self.instances.update(_save_be)
        self.store.record_audit(
            operator,
            "deploy_ready",
            target=service,
            tag=tag,
            node_id=node.id,
            detail=f"port={host_port} xmx={xmx} commit={commit_sha}",
        )
        self._log_job(job_id, f"stage=done node={node.id} port={host_port} commit={commit_sha}")
        return {"ok": True, "commit_sha": commit_sha, "artifact_path": str(art_path), "http_port": host_port}
