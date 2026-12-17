"""Node-pool container runtime driver (`sleep`, `wake`, `logs`, `logs-summary`)."""

from __future__ import annotations

from collections import deque
from http import HTTPStatus
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from ..config import ClusterNodeConfig, JVM_MEM_RE, LaneBoxConfig, SERVICE_NAME_RE
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .smoke_probe import TAG_SAFE_RE

_SECRET_MASK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1***"),
    (re.compile(r"((?:password|passwd|secret|access_token|token|apikey)\s*[=:]\s*)[^\s,;'\"]+", re.I), r"\1***"),
]
_ERROR_RE = re.compile(r"\bERROR\b|\bException\b|\bFatal\b|Caused by:", re.I)
_WARN_RE = re.compile(r"\bWARN\b", re.I)
_CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


def mask_secrets(text: str) -> str:
    """Redact common bearer tokens and credential pairs from log output."""
    out = str(text or "")
    for rx, repl in _SECRET_MASK_PATTERNS:
        out = rx.sub(repl, out)
    return out


class DockerRuntimeDriver:
    """Executes container actions locally (`docker`) or over SSH on configured worker nodes."""

    def __init__(
        self,
        cfg: LaneBoxConfig,
        instances: InstancesRepo,
        store: SQLiteStore,
        *,
        container_prefix: str | None = None,
        container_hooks: list[Any] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.cfg = cfg
        self.instances = instances
        self.store = store
        self.container_prefix = str(container_prefix or cfg.cluster.container_prefix or "lanebox").strip() or "lanebox"
        self.container_hooks = list(container_hooks or [])
        self._runner = runner

    def container_name(self, service: str, tag: str) -> str:
        return f"{self.container_prefix}-{service}-{tag}"

    def resolve_container_name(self, service: str, tag: str, meta: Any = None) -> str:
        if isinstance(meta, dict):
            custom = str(meta.get("container_name") or "").strip()
            if custom and _CONTAINER_NAME_RE.fullmatch(custom):
                return custom
        return self.container_name(service, tag)

    def _find_node(self, node_id: str) -> ClusterNodeConfig | None:
        for node in self.cfg.cluster.nodes:
            if node.id == node_id:
                return node
        return self.cfg.cluster.nodes[0] if self.cfg.cluster.nodes else ClusterNodeConfig(id="node-1")

    def run_on_node(self, node: ClusterNodeConfig, cmd: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if node.mode == "ssh" and node.ip and node.ip not in ("127.0.0.1", "localhost"):
            full_cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", node.ip, *cmd]
        else:
            full_cmd = cmd
        return self._runner(full_cmd, capture_output=True, text=True, timeout=timeout, check=False)

    def _validate_target(self, service: str, tag: str) -> tuple[int, dict[str, Any]] | None:
        if not SERVICE_NAME_RE.fullmatch(service) or (self.cfg.backend_services and service not in self.cfg.backend_services):
            return int(HTTPStatus.BAD_REQUEST), {"error": f"unknown or invalid service: {service}"}
        if not TAG_SAFE_RE.fullmatch(tag) or tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid or protected tag: {tag}"}
        return None

    def sleep_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        self.run_on_node(node, ["docker", "update", "--restart=no", cname], timeout=10)
        proc = self.run_on_node(node, ["docker", "stop", "-t", "10", cname], timeout=25)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker stop failed"}

        def _mark(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m["sleeping"] = True
                m["container_status"] = "Exited (sleeping)"

        self.instances.update(_mark)
        self.store.record_audit(operator, "service_sleep", target=service, tag=tag, node_id=node.id, detail="container stopped keeping artifacts")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "sleeping": True}

    def wake_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        proc = self.run_on_node(node, ["docker", "start", cname], timeout=30)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker start failed"}
        self.run_on_node(node, ["docker", "update", "--restart=unless-stopped", cname], timeout=10)

        def _clear(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m.pop("sleeping", None)
                m["container_status"] = "Up (waking)"

        self.instances.update(_clear)
        self.store.record_audit(operator, "service_wake", target=service, tag=tag, node_id=node.id, detail="container started")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "sleeping": False}

    def restart_service(self, service: str, tag: str, *, operator: str = "unknown") -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}")
        if not isinstance(meta, dict):
            return int(HTTPStatus.NOT_FOUND), {"error": f"instance not found: {service}:{tag}"}
        node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        proc = self.run_on_node(node, ["docker", "restart", "-t", "10", cname], timeout=45)
        if proc.returncode != 0:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": proc.stderr.strip() or "docker restart failed"}

        def _mark(d: dict[str, Any]) -> None:
            m = (d.get("backend") or {}).get(f"{service}:{tag}")
            if isinstance(m, dict):
                m.pop("sleeping", None)
                m["container_status"] = "Up (restarted)"

        self.instances.update(_mark)
        self.store.record_audit(operator, "service_restart", target=service, tag=tag, node_id=node.id, detail="container restarted")
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname, "restarted": True}

    def fetch_logs(
        self,
        service: str,
        tag: str,
        *,
        lines: int = 120,
        level: str = "",
        q: str = "",
        max_bytes: int = 65536,
    ) -> tuple[int, dict[str, Any]]:
        err = self._validate_target(service, tag)
        if err:
            return err
        inst = self.instances.read()
        meta = (inst.get("backend") or {}).get(f"{service}:{tag}") or {}
        node = self._find_node(str((meta if isinstance(meta, dict) else {}).get("node_id") or (meta if isinstance(meta, dict) else {}).get("node") or "node-1"))
        assert node is not None
        has_custom_cname = isinstance(meta, dict) and bool(str(meta.get("container_name") or "").strip()) and bool(_CONTAINER_NAME_RE.fullmatch(str(meta.get("container_name") or "").strip()))
        cname = self.resolve_container_name(service, tag, meta)
        tail_n = max(1, min(2000, int(lines or 120)))
        log_file_raw = str(meta.get("log_file") or "").strip() if isinstance(meta, dict) else ""
        raw: list[str] | None = None
        if log_file_raw:
            lp = Path(log_file_raw).expanduser()
            if lp.is_file():
                with lp.open("r", encoding="utf-8", errors="replace") as fh:
                    raw = [ln.rstrip("\r\n") for ln in deque(fh, maxlen=tail_n)]
                if not has_custom_cname:
                    cname = lp.name
        if raw is None:
            try:
                proc = self.run_on_node(node, ["docker", "logs", "--tail", str(tail_n), cname], timeout=15)
            except FileNotFoundError as exc:
                return int(HTTPStatus.NOT_FOUND), {"error": f"docker unavailable and no log_file configured ({exc})"}
            if proc.returncode != 0:
                return int(HTTPStatus.NOT_FOUND), {"error": proc.stderr.strip() or f"container {cname} logs unavailable"}
            raw = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).splitlines()
        lvl = level.strip().upper()
        kw = q.strip().lower()
        filtered: list[str] = []
        for ln in raw:
            if lvl == "ERROR" and not _ERROR_RE.search(ln):
                continue
            if lvl == "WARN" and not (_WARN_RE.search(ln) or _ERROR_RE.search(ln)):
                continue
            if kw and kw not in ln.lower():
                continue
            filtered.append(ln)
        kept = filtered[-tail_n:]
        joined = mask_secrets("\n".join(kept))
        encoded = joined.encode("utf-8", errors="replace")
        truncated = False
        if len(encoded) > max_bytes:
            truncated = True
            joined = encoded[-max_bytes:].decode("utf-8", errors="ignore")
        return int(HTTPStatus.OK), {
            "ok": True,
            "container": cname,
            "node_id": node.id,
            "returned_lines": len(joined.splitlines()) if joined else 0,
            "truncated": truncated,
            "logs": joined,
        }

    def summarize_logs(self, service: str, tag: str, *, lines: int = 500) -> tuple[int, dict[str, Any]]:
        code, payload = self.fetch_logs(service, tag, lines=lines)
        if code >= 400:
            return code, payload
        raw_lines = (payload.get("logs") or "").splitlines()
        err_cnt = 0
        warn_cnt = 0
        sigs: dict[str, dict[str, Any]] = {}
        ring: deque[str] = deque(maxlen=4)
        for ln in raw_lines:
            ring.append(ln)
            if _ERROR_RE.search(ln):
                err_cnt += 1
                sig = re.sub(r"\d+", "<N>", ln.strip())[:140]
                bucket = sigs.setdefault(sig, {"signature": sig, "count": 0, "sample": ""})
                bucket["count"] += 1
                bucket["sample"] = "\n".join(ring)
            elif _WARN_RE.search(ln):
                warn_cnt += 1
        top = sorted(sigs.values(), key=lambda x: x["count"], reverse=True)[:10]
        return int(HTTPStatus.OK), {
            "ok": True,
            "container": payload["container"],
            "error_count": err_cnt,
            "warn_count": warn_cnt,
            "top_errors": top,
        }

    def inspect_container_state(self, service: str, tag: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Inspect container running status, OOMKilled flag, and ExitCode via docker inspect."""
        node = self._find_node(str((meta or {}).get("node_id") or (meta or {}).get("node") or "node-1"))
        assert node is not None
        cname = self.resolve_container_name(service, tag, meta)
        try:
            proc = self.run_on_node(
                node,
                ["docker", "inspect", "--format", "{{.State.Status}}|{{.State.OOMKilled}}|{{.State.ExitCode}}", cname],
                timeout=8,
            )
        except FileNotFoundError:
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        if proc.returncode != 0:
            err_txt = (proc.stderr or "").lower()
            if "no such object" in err_txt or "no such container" in err_txt:
                return {"reachable": True, "status": "missing", "oom_killed": False, "exit_code": 0}
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        raw = (proc.stdout or "").strip()
        parts = raw.split("|")
        if len(parts) != 3:
            return {"reachable": False, "status": "unknown", "oom_killed": False, "exit_code": 0}
        status, oom_raw, exit_raw = parts
        try:
            exit_code = int(exit_raw)
        except ValueError:
            exit_code = 0
        return {
            "reachable": True,
            "status": status.strip().lower(),
            "oom_killed": oom_raw.strip().lower() == "true",
            "exit_code": exit_code,
        }

    def deploy_backend_container(
        self,
        *,
        service: str,
        tag: str,
        node: ClusterNodeConfig,
        artifact_path: Path | str,
        host_port: int,
        container_port: int = 8080,
        jvm_xmx: str = "1024m",
        env_vars: dict[str, str] | None = None,
        java_opts_extra: list[str] | None = None,
        image: str = "eclipse-temurin:17-jre-alpine",
        network_mode: str = "bridge",
        dns_servers: tuple[str, ...] | list[str] = (),
        extra_hosts: tuple[str, ...] | list[str] = (),
        volumes: tuple[str, ...] | list[str] = (),
        health_path: str = "/actuator/health",
        health_timeout: int = 30,
    ) -> tuple[bool, dict[str, Any]]:
        """Launch or replace a backend container on local or remote SSH `node` and optionally poll health."""
        err = self._validate_target(service, tag)
        if err:
            return False, {"error": err[1]["error"]}
        xmx = str(jvm_xmx or "1024m").strip()
        if not JVM_MEM_RE.fullmatch(xmx):
            return False, {"error": f"invalid jvm_xmx: {xmx!r}"}
        hport = int(host_port)
        cport = int(container_port)
        if not (1 <= hport <= 65535 and 1 <= cport <= 65535):
            return False, {"error": "invalid port range"}
        nmode = str(network_mode or "bridge").strip().lower()
        if nmode not in {"bridge", "host"}:
            return False, {"error": f"unsupported network_mode: {network_mode!r}"}
        art = Path(artifact_path).expanduser().resolve()
        if not art.exists():
            return False, {"error": f"artifact not found: {art}"}

        is_remote = node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost")
        mount_src = str(art)
        if is_remote:
            remote_dir = f"/opt/lanebox/artifacts/{service}/{tag}"
            remote_art = f"{remote_dir}/{art.name}"
            mk = self.run_on_node(node, ["mkdir", "-p", remote_dir], timeout=15)
            if mk.returncode != 0:
                return False, {"error": f"remote mkdir failed: {(mk.stderr or mk.stdout).strip()[:200]}"}
            scp_proc = self._runner(
                ["scp", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", str(art), f"{node.ip}:{remote_art}"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if scp_proc.returncode != 0:
                return False, {"error": f"scp artifact sync failed: {(scp_proc.stderr or scp_proc.stdout).strip()[:200]}"}
            mount_src = remote_art

        cname = self.container_name(service, tag)
        self.run_on_node(node, ["docker", "rm", "-f", cname], timeout=15)

        eff_cport = hport if nmode == "host" else cport
        xms_num = max(128, int(int(xmx[:-1]) * (1024 if xmx.lower().endswith("g") else 1) // 2))
        java_opts_parts = [f"-Xms{xms_num}m", f"-Xmx{xmx}", "-XX:+UseSerialGC", f"-Dserver.port={eff_cport}"]
        for flag in java_opts_extra or []:
            s = str(flag or "").strip()
            if s and "\n" not in s and "\r" not in s:
                java_opts_parts.append(s)

        merged_env: dict[str, str] = {
            "LANEBOX_TAG": tag,
            "SERVER_PORT": str(eff_cport),
            "JAVA_OPTS": " ".join(java_opts_parts),
        }
        for ek, ev in (env_vars or {}).items():
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(ek)):
                merged_env[str(ek)] = str(ev)

        cmd: list[str] = ["docker", "run", "-d", "--name", cname, "--restart", "unless-stopped"]
        if nmode == "host":
            cmd.extend(["--network", "host"])
        else:
            bind_ip = node.ip if is_remote else "127.0.0.1"
            cmd.extend(
                [
                    "-p",
                    f"{bind_ip}:{hport}:{cport}",
                    "--add-host=host.docker.internal:host-gateway",
                ]
            )
        is_jar = art.suffix.lower() == ".jar"
        container_art = "/app/app.jar" if is_jar else "/app/service-bin"
        for dns in dns_servers:
            s_dns = str(dns or "").strip()
            if s_dns:
                cmd.extend(["--dns", s_dns])
        for eh in extra_hosts:
            s_eh = str(eh or "").strip()
            if s_eh:
                cmd.extend(["--add-host", s_eh])
        cmd.extend(["-v", f"{mount_src}:{container_art}:ro"])
        for vol in volumes:
            s_vol = str(vol or "").strip()
            if s_vol:
                cmd.extend(["-v", s_vol])
        for hook in self.container_hooks:
            hook.before_run(service=service, tag=tag, node=node, cmd=cmd, env_vars=merged_env)
        for ek, ev in sorted(merged_env.items()):
            cmd.extend(["-e", f"{ek}={ev}"])
        if is_jar:
            cmd.extend([image, "sh", "-c", "exec java $JAVA_OPTS -jar /app/app.jar"])
        else:
            cmd.extend([image, "sh", "-c", "cp /app/service-bin /tmp/lane-svc && chmod +x /tmp/lane-svc && exec /tmp/lane-svc"])

        try:
            proc = self.run_on_node(node, cmd, timeout=45)
        except FileNotFoundError as exc:
            return False, {"container_name": cname, "http_port": hport, "error": f"docker unavailable: {exc}"}
        if proc.returncode != 0:
            return False, {
                "container_name": cname,
                "http_port": hport,
                "error": (proc.stderr or proc.stdout or "docker run failed").strip()[:400],
            }

        if health_timeout > 0:
            probe_host = "127.0.0.1" if node.ip in ("", "127.0.0.1", "localhost") else node.ip
            hpath = health_path if str(health_path).startswith("/") else f"/{health_path}"
            probe_url = f"http://{probe_host}:{hport}{hpath}"
            deadline = time.monotonic() + float(health_timeout)
            healthy = False
            last_err = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(probe_url, timeout=2.0) as resp:
                        if 200 <= int(getattr(resp, "status", 200)) < 400:
                            healthy = True
                            break
                except Exception as exc:
                    last_err = str(exc)[:200]
                time.sleep(0.5)
            if not healthy:
                return False, {
                    "container_name": cname,
                    "http_port": hport,
                    "error": f"health check timed out on {probe_url}: {last_err}",
                }

        return True, {"container_name": cname, "http_port": hport, "node_id": node.id, "network_mode": nmode}

    def teardown_service(
        self,
        service: str,
        tag: str,
        *,
        operator: str = "unknown",
        work_dir: Path | None = None,
        expected_metadata: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Remove a service; automatic callers may fence against redeploys and active jobs."""
        err = self._validate_target(service, tag)
        if err:
            return err
        result: dict[str, Any] = {}
        identity_fields = (
            "service", "tag", "deployed_commit_sha", "commit", "deployed_at", "deployment_id",
            "branch", "node_id", "node", "container_name", "container", "worktree_dir", "artifact_path",
        )

        def _remove(doc: dict[str, Any]) -> None:
            meta = (doc.get("backend") or {}).get(f"{service}:{tag}")
            if not isinstance(meta, dict):
                result.update(status=HTTPStatus.NOT_FOUND, error="instance not found")
                return
            if expected_metadata is not None and any(meta.get(k) != expected_metadata.get(k) for k in identity_fields):
                result.update(status=HTTPStatus.CONFLICT, error="deployment changed")
                return
            node = self._find_node(str(meta.get("node_id") or meta.get("node") or "node-1"))
            if node is None:
                result.update(status=HTTPStatus.CONFLICT, error="deployment node not found")
                return
            cname = self.resolve_container_name(service, tag, meta)
            try:
                proc = self.run_on_node(node, ["docker", "rm", "-f", cname], timeout=20)
                if proc.returncode != 0:
                    result.update(status=HTTPStatus.BAD_GATEWAY, error="container removal failed")
                    return
                if node.mode == "ssh" and node.ip not in ("", "127.0.0.1", "localhost"):
                    self.run_on_node(node, ["rm", "-rf", f"/opt/lanebox/artifacts/{service}/{tag}"], timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                result.update(status=HTTPStatus.BAD_GATEWAY, error="container removal unavailable")
                return

            if work_dir is not None:
                wroot = work_dir.resolve()
                wt = (wroot / "worktrees" / service / tag).resolve()
                try:
                    wt.relative_to(wroot)
                    if wt.is_dir():
                        shutil.rmtree(wt, ignore_errors=True)
                except ValueError:
                    pass
            (doc.get("backend") or {}).pop(f"{service}:{tag}", None)
            result.update(status=HTTPStatus.OK, container=cname, node_id=node.id)

        def operation() -> None:
            # Hold the instance lock through resource removal and unregistering, not
            # just the identity read. Job insertion is also excluded for auto-reaping.
            self.instances.update(_remove)
            if result.get("status") == HTTPStatus.OK:
                # Also fence ancillary registrations and the success audit: a new
                # deployment must not lose its freshly registered XXL executor.
                self.store.delete_xxl_executor(service, tag)
                self.store.record_audit(
                    operator, "service_teardown", target=service, tag=tag,
                    node_id=result["node_id"],
                    detail=f"container={result['container']}" + (
                        f" commit={expected_metadata.get('deployed_commit_sha') or expected_metadata.get('commit') or ''}"
                        if expected_metadata is not None else ""
                    ),
                )

        if expected_metadata is not None:
            allowed, _ = self.store.run_if_no_active_job(
                kind="backend", service=service, tag=tag, operation=operation,
            )
            if not allowed:
                return int(HTTPStatus.CONFLICT), {"error": "deployment job active"}
        else:
            operation()
        status = int(result.get("status", HTTPStatus.CONFLICT))
        if status >= 400:
            if status == HTTPStatus.BAD_GATEWAY:
                self.store.record_audit(operator, "service_teardown", target=service, tag=tag,
                                        result="failed", detail=result["error"])
            return status, {"error": result.get("error", "teardown cancelled")}
        cname = result["container"]
        return int(HTTPStatus.OK), {"ok": True, "service": service, "tag": tag, "container": cname}

    def teardown_lane(
        self,
        tag: str,
        *,
        operator: str = "unknown",
        work_dir: Path | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Teardown all backend containers and frontend registration belonging to `tag`."""
        clean_tag = str(tag or "").strip()
        if not TAG_SAFE_RE.fullmatch(clean_tag) or clean_tag == "baseline":
            return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid or protected tag: {tag}"}

        inst = self.instances.read()
        svcs = sorted(
            {
                str(m.get("service"))
                for m in (inst.get("backend") or {}).values()
                if isinstance(m, dict) and m.get("tag") == clean_tag and m.get("service")
            }
        )
        has_frontend = isinstance((inst.get("frontend") or {}).get(clean_tag), dict)
        if not svcs and not has_frontend:
            return int(HTTPStatus.NOT_FOUND), {"error": f"lane not found: {clean_tag}"}

        removed_services: list[str] = []
        for svc in svcs:
            sc, _ = self.teardown_service(svc, clean_tag, operator=operator, work_dir=work_dir)
            if sc < 400:
                removed_services.append(svc)

        if has_frontend:
            def _rm_fe(doc: dict[str, Any]) -> None:
                (doc.get("frontend") or {}).pop(clean_tag, None)

            self.instances.update(_rm_fe)
            if work_dir is not None:
                wroot = work_dir.resolve()
                fe_dir = (wroot / "frontends" / clean_tag).resolve()
                try:
                    fe_dir.relative_to(wroot)
                    if fe_dir.is_dir():
                        shutil.rmtree(fe_dir, ignore_errors=True)
                except ValueError:
                    pass

        self.store.record_audit(
            operator,
            "lane_teardown",
            target=clean_tag,
            tag=clean_tag,
            detail=f"services={','.join(removed_services) or '-'} frontend={has_frontend}",
        )
        return int(HTTPStatus.OK), {
            "ok": True,
            "tag": clean_tag,
            "removed_services": removed_services,
            "removed_frontend": has_frontend,
        }
