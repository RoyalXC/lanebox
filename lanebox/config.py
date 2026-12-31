"""Declarative configuration loader and schema validator for `lanebox.yaml`."""

from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
from pathlib import Path
import re
from typing import Any

from .yaml_lite import parse_yaml

JVM_MEM_RE = re.compile(r"^([1-9][0-9]{2,3}[mM]|[1-4][gG])$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,63}$")
NODE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}$")
SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
CONTAINER_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    base_domain: str
    upstream_gateway: str
    smoke_ingress_base: str
    default_entry_path: str = "/"
    ttl_days: int = 3
    work_dir: str = ""


@dataclass(frozen=True)
class RoutingConfig:
    lane_header: str = "X-Lane-Tag"
    tag_sources: tuple[str, ...] = ("subdomain", "header", "cookie")


@dataclass(frozen=True)
class SecurityConfig:
    auth_mode: str = "local_token"
    admin_token_env: str = "LANEBOX_ADMIN_TOKEN"
    enable_local_ca: bool = True
    trusted_internal_cidrs: tuple[str, ...] = ()
    forward_auth_user_header: str = "X-Forwarded-User"
    forward_auth_role_header: str = "X-Forwarded-Role"
    forward_auth_admin_users: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClusterNodeConfig:
    id: str
    mode: str = "local"
    ip: str = "127.0.0.1"
    max_containers: int = 8


@dataclass(frozen=True)
class ClusterConfig:
    min_free_mem_mb: int = 1536
    sql_change_patterns: tuple[str, ...] = ("\\.sql$", "/db/migration/", "liquibase", "flyway")
    nodes: tuple[ClusterNodeConfig, ...] = ()
    auto_teardown_merged: bool = False
    container_prefix: str = "lanebox"
    dns_servers: tuple[str, ...] = ()
    extra_hosts: tuple[str, ...] = ()
    merged_grace_minutes: int = 0
    artifact_max_per_service: int = 6
    artifact_max_total_mb: int = 3072
    nacos_verify_soak_sec: float = 0.0
    log_mount_targets: tuple[str, ...] = ("/app/logs", "/var/log/app", "/logs")


@dataclass(frozen=True)
class BackendServiceConfig:
    name: str
    repo_url: str
    builder: str = "maven_jar"
    build_args: str = ""
    health_path: str = "/actuator/health"
    default_xmx: str = "1024m"
    plugins: tuple[str, ...] = ()
    container_port: int = 8080
    docker_image: str = "eclipse-temurin:17-jre-alpine"
    network_mode: str = "bridge"
    env: tuple[tuple[str, str], ...] = ()
    volumes: tuple[str, ...] = ()
    fast_patch: bool = False
    log_dir: str = ""
    log_mount_target: str = ""
    metrics_path: str = "/actuator/prometheus"


@dataclass(frozen=True)
class FrontendServiceConfig:
    name: str
    repo_url: str
    builder: str = "pnpm_dist"
    inject_overlay: bool = True
    frontend_versions_root: str = ""


@dataclass(frozen=True)
class NotifierProviderConfig:
    type: str
    webhook_url_env: str
    secret_env: str = ""
    events: tuple[str, ...] = (
        "deploy_failed",
        "container_abnormal",
        "ttl_expiring",
        "merged_auto_teardown",
        "host_resource_low",
    )


@dataclass(frozen=True)
class NotificationsConfig:
    warn_ttl_hours: int = 4
    resource_cooldown_sec: int = 7200
    providers: tuple[NotifierProviderConfig, ...] = ()


@dataclass(frozen=True)
class PluginsConfig:
    modules: tuple[str, ...] = ()
    extra_head_scripts: tuple[str, ...] = ()
    extra_body_scripts: tuple[str, ...] = ()
    extra_dashboard_scripts: tuple[str, ...] = ()
    extra_nginx_includes: tuple[str, ...] = ()


@dataclass(frozen=True)
class LaneBoxConfig:
    project: ProjectConfig
    routing: RoutingConfig
    security: SecurityConfig
    cluster: ClusterConfig
    backend_services: dict[str, BackendServiceConfig] = field(default_factory=dict)
    frontend_services: dict[str, FrontendServiceConfig] = field(default_factory=dict)
    adapters: dict[str, dict[str, Any]] = field(default_factory=dict)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)


def _as_dict(val: Any, ctx: str) -> dict[str, Any]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"{ctx} must be a mapping")
    return val


def _as_str_list(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if val is None:
        return default
    if not isinstance(val, list):
        raise ValueError("expected a list of strings")
    return tuple(str(x).strip() for x in val if str(x).strip())


def validate_config_dict(raw: dict[str, Any]) -> LaneBoxConfig:
    """Validate a raw dictionary loaded from `lanebox.yaml`."""
    proj_raw = _as_dict(raw.get("project"), "project")
    base_domain = str(proj_raw.get("base_domain") or "").strip().lower().lstrip(".")
    if not base_domain:
        raise ValueError("project.base_domain is required")
    entry_path = str(proj_raw.get("default_entry_path") or "/").strip()
    if not entry_path.startswith("/"):
        entry_path = "/" + entry_path
    ttl_days = int(proj_raw.get("ttl_days") or 3)
    if not (1 <= ttl_days <= 30):
        raise ValueError("project.ttl_days must be between 1 and 30")
    upstream_gw = str(proj_raw.get("upstream_gateway") or "").strip()
    smoke_base = str(proj_raw.get("smoke_ingress_base") or upstream_gw or "http://127.0.0.1:80").strip()
    work_dir = str(proj_raw.get("work_dir") or "").strip()
    if work_dir and (any(ch in "\r\n\x00" for ch in work_dir) or ".." in Path(work_dir).parts):
        raise ValueError(f"invalid project.work_dir: {work_dir!r}")
    project = ProjectConfig(
        name=str(proj_raw.get("name") or "lanebox").strip(),
        base_domain=base_domain,
        upstream_gateway=upstream_gw,
        smoke_ingress_base=smoke_base,
        default_entry_path=entry_path,
        ttl_days=ttl_days,
        work_dir=work_dir,
    )

    rt_raw = _as_dict(raw.get("routing"), "routing")
    lane_header = str(rt_raw.get("lane_header") or "X-Lane-Tag").strip()
    if not HEADER_NAME_RE.fullmatch(lane_header):
        raise ValueError(f"invalid routing.lane_header: {lane_header!r}")
    routing = RoutingConfig(
        lane_header=lane_header,
        tag_sources=_as_str_list(rt_raw.get("tag_sources"), ("subdomain", "header", "cookie")),
    )

    sec_raw = _as_dict(raw.get("security"), "security")
    auth_mode = str(sec_raw.get("auth_mode") or "local_token").strip()
    if auth_mode not in {"local_token", "forward_auth", "hybrid", "header_proxy", "oidc"}:
        raise ValueError(f"unsupported security.auth_mode: {auth_mode!r}")
    cidrs_raw = _as_str_list(sec_raw.get("trusted_internal_cidrs"), ())
    for cidr in cidrs_raw:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError(f"invalid security.trusted_internal_cidrs entry {cidr!r}: {exc}") from exc
    fa_user_hdr = str(sec_raw.get("forward_auth_user_header") or "X-Forwarded-User").strip()
    fa_role_hdr = str(sec_raw.get("forward_auth_role_header") or "X-Forwarded-Role").strip()
    for hdr_val, hdr_ctx in ((fa_user_hdr, "forward_auth_user_header"), (fa_role_hdr, "forward_auth_role_header")):
        if not HEADER_NAME_RE.fullmatch(hdr_val):
            raise ValueError(f"invalid security.{hdr_ctx}: {hdr_val!r}")
    security = SecurityConfig(
        auth_mode=auth_mode,
        admin_token_env=str(sec_raw.get("admin_token_env") or "LANEBOX_ADMIN_TOKEN").strip(),
        enable_local_ca=bool(sec_raw.get("enable_local_ca", True)),
        trusted_internal_cidrs=cidrs_raw,
        forward_auth_user_header=fa_user_hdr,
        forward_auth_role_header=fa_role_hdr,
        forward_auth_admin_users=_as_str_list(sec_raw.get("forward_auth_admin_users"), ()),
    )

    cl_raw = _as_dict(raw.get("cluster"), "cluster")
    min_mem = int(cl_raw.get("min_free_mem_mb", 1536))
    if min_mem < 0:
        raise ValueError("cluster.min_free_mem_mb must be >= 0")
    patterns = _as_str_list(
        cl_raw.get("sql_change_patterns"),
        ("\\.sql$", "/db/migration/", "liquibase", "flyway"),
    )
    for pat in patterns:
        re.compile(pat)

    dns_servers = _as_str_list(cl_raw.get("dns_servers"), ())
    for dns_ip in dns_servers:
        try:
            ipaddress.ip_address(dns_ip)
        except ValueError as exc:
            raise ValueError(f"invalid cluster.dns_servers entry {dns_ip!r}: {exc}") from exc

    extra_hosts = _as_str_list(cl_raw.get("extra_hosts"), ())
    for eh in extra_hosts:
        if any(ch.isspace() for ch in eh) or ":" not in eh:
            raise ValueError(f"invalid cluster.extra_hosts entry {eh!r}: expected '<host>:<ip>'")
        host_part, ip_part = eh.rsplit(":", 1)
        if not host_part or any(c in host_part for c in ("/", "\\", "'", '"')):
            raise ValueError(f"invalid cluster.extra_hosts hostname {host_part!r}")
        try:
            ipaddress.ip_address(ip_part)
        except ValueError as exc:
            raise ValueError(f"invalid cluster.extra_hosts IP in {eh!r}: {exc}") from exc

    merged_grace_minutes = int(cl_raw.get("merged_grace_minutes", 0))
    if merged_grace_minutes < 0:
        raise ValueError("cluster.merged_grace_minutes must be >= 0")
    artifact_max_per_service = int(cl_raw.get("artifact_max_per_service", 6))
    if artifact_max_per_service < 1:
        raise ValueError("cluster.artifact_max_per_service must be >= 1")
    artifact_max_total_mb = int(cl_raw.get("artifact_max_total_mb", 3072))
    if artifact_max_total_mb < 64:
        raise ValueError("cluster.artifact_max_total_mb must be >= 64")
    nacos_verify_soak_sec = float(cl_raw.get("nacos_verify_soak_sec", 0.0))
    if nacos_verify_soak_sec < 0.0:
        raise ValueError("cluster.nacos_verify_soak_sec must be >= 0")
    container_prefix = str(cl_raw.get("container_prefix") or "lanebox").strip()
    if not CONTAINER_PREFIX_RE.fullmatch(container_prefix):
        raise ValueError(f"invalid cluster.container_prefix: {container_prefix!r}")
    log_mount_targets = _as_str_list(cl_raw.get("log_mount_targets"), ("/app/logs", "/var/log/app", "/logs"))
    for mt in log_mount_targets:
        if not mt.startswith("/") or any(ch.isspace() for ch in mt) or ".." in mt.split("/"):
            raise ValueError(f"invalid cluster.log_mount_targets entry: {mt!r}")

    nodes_out: list[ClusterNodeConfig] = []
    for n_raw in cl_raw.get("nodes") or []:
        nd = _as_dict(n_raw, "cluster.nodes[]")
        nid = str(nd.get("id") or "").strip()
        if not NODE_ID_RE.fullmatch(nid):
            raise ValueError(f"invalid cluster node id: {nid!r}")
        nodes_out.append(
            ClusterNodeConfig(
                id=nid,
                mode=str(nd.get("mode") or "local").strip(),
                ip=str(nd.get("ip") or "127.0.0.1").strip(),
                max_containers=max(1, int(nd.get("max_containers") or 8)),
            )
        )
    cluster = ClusterConfig(
        min_free_mem_mb=min_mem,
        sql_change_patterns=patterns,
        nodes=tuple(nodes_out),
        auto_teardown_merged=bool(cl_raw.get("auto_teardown_merged", False)),
        container_prefix=container_prefix,
        dns_servers=dns_servers,
        extra_hosts=extra_hosts,
        merged_grace_minutes=merged_grace_minutes,
        artifact_max_per_service=artifact_max_per_service,
        artifact_max_total_mb=artifact_max_total_mb,
        nacos_verify_soak_sec=nacos_verify_soak_sec,
        log_mount_targets=log_mount_targets,
    )

    svcs_raw = _as_dict(raw.get("services"), "services")
    be_map: dict[str, BackendServiceConfig] = {}
    for svc_name, s_raw in _as_dict(svcs_raw.get("backend"), "services.backend").items():
        if not SERVICE_NAME_RE.fullmatch(svc_name):
            raise ValueError(f"invalid backend service name: {svc_name!r}")
        sd = _as_dict(s_raw, f"services.backend.{svc_name}")
        xmx = str(sd.get("default_xmx") or "1024m").strip()
        if not JVM_MEM_RE.fullmatch(xmx):
            raise ValueError(f"invalid default_xmx for {svc_name}: {xmx!r}")
        hp = str(sd.get("health_path") or "/actuator/health").strip()
        if not hp.startswith("/"):
            raise ValueError(f"health_path for {svc_name} must start with '/'")
        cport = int(sd.get("container_port") or 8080)
        if not (1 <= cport <= 65535):
            raise ValueError(f"invalid container_port for {svc_name}: {cport}")
        dimg = str(sd.get("docker_image") or "eclipse-temurin:17-jre-alpine").strip()
        if not dimg or any(ch.isspace() for ch in dimg):
            raise ValueError(f"invalid docker_image for {svc_name}: {dimg!r}")
        nmode = str(sd.get("network_mode") or "bridge").strip().lower()
        if nmode not in {"bridge", "host"}:
            raise ValueError(f"network_mode for {svc_name} must be 'bridge' or 'host'")
        env_raw = _as_dict(sd.get("env"), f"services.backend.{svc_name}.env")
        env_pairs: list[tuple[str, str]] = []
        for ek, ev in sorted(env_raw.items()):
            ks = str(ek).strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ks):
                raise ValueError(f"invalid env key {ks!r} for {svc_name}")
            env_pairs.append((ks, str(ev if ev is not None else "")))
        vols_raw = _as_str_list(sd.get("volumes"), ())
        for vol in vols_raw:
            if any(ch.isspace() for ch in vol):
                raise ValueError(f"invalid volume spec {vol!r} for {svc_name}: whitespace not allowed")
            parts = vol.split(":")
            if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
                raise ValueError(f"invalid volume spec {vol!r} for {svc_name}: expected '<src>:<dst>[:ro|rw]'")
            if not parts[1].startswith("/") or ".." in parts[1].split("/"):
                raise ValueError(f"invalid volume container path {parts[1]!r} for {svc_name}")
            if len(parts) == 3 and parts[2] not in {"ro", "rw"}:
                raise ValueError(f"invalid volume mode {parts[2]!r} for {svc_name}: expected 'ro' or 'rw'")
        log_dir = str(sd.get("log_dir") or "").strip()
        if log_dir and (any(ch.isspace() for ch in log_dir) or ".." in Path(log_dir).parts):
            raise ValueError(f"invalid log_dir for {svc_name}: {log_dir!r}")
        log_mount_target = str(sd.get("log_mount_target") or "").strip()
        if log_mount_target and (
            not log_mount_target.startswith("/")
            or any(ch.isspace() for ch in log_mount_target)
            or ".." in log_mount_target.split("/")
        ):
            raise ValueError(f"invalid log_mount_target for {svc_name}: {log_mount_target!r}")
        metrics_path = str(sd.get("metrics_path") or "/actuator/prometheus").strip()
        if (
            not metrics_path.startswith("/")
            or "://" in metrics_path
            or any(ch.isspace() for ch in metrics_path)
            or ".." in metrics_path.split("/")
        ):
            raise ValueError(f"invalid metrics_path for {svc_name}: {metrics_path!r}")
        be_map[svc_name] = BackendServiceConfig(
            name=svc_name,
            repo_url=str(sd.get("repo_url") or "").strip(),
            builder=str(sd.get("builder") or "maven_jar").strip(),
            build_args=str(sd.get("build_args") or "").strip(),
            health_path=hp,
            default_xmx=xmx,
            plugins=_as_str_list(sd.get("plugins"), ()),
            container_port=cport,
            docker_image=dimg,
            network_mode=nmode,
            env=tuple(env_pairs),
            volumes=vols_raw,
            fast_patch=bool(sd.get("fast_patch", False)),
            log_dir=log_dir,
            log_mount_target=log_mount_target,
            metrics_path=metrics_path,
        )

    fe_map: dict[str, FrontendServiceConfig] = {}
    for repo_name, f_raw in _as_dict(svcs_raw.get("frontend"), "services.frontend").items():
        if not SERVICE_NAME_RE.fullmatch(repo_name):
            raise ValueError(f"invalid frontend service name: {repo_name!r}")
        fd = _as_dict(f_raw, f"services.frontend.{repo_name}")
        fe_map[repo_name] = FrontendServiceConfig(
            name=repo_name,
            repo_url=str(fd.get("repo_url") or "").strip(),
            builder=str(fd.get("builder") or "pnpm_dist").strip(),
            inject_overlay=bool(fd.get("inject_overlay", True)),
            frontend_versions_root=str(fd.get("frontend_versions_root") or "").strip(),
        )

    adapters_raw = _as_dict(raw.get("adapters"), "adapters")
    adapters_out: dict[str, dict[str, Any]] = {}
    for ak, av in adapters_raw.items():
        adapters_out[str(ak)] = _as_dict(av, f"adapters.{ak}")

    nt_raw = _as_dict(raw.get("notifications"), "notifications")
    providers_out: list[NotifierProviderConfig] = []
    for pr in nt_raw.get("providers") or []:
        pd = _as_dict(pr, "notifications.providers[]")
        ptype = str(pd.get("type") or "webhook").strip().lower()
        if ptype not in {"feishu", "webhook", "slack", "dingtalk", "wecom"}:
            raise ValueError(f"unsupported notification provider type: {ptype!r}")
        providers_out.append(
            NotifierProviderConfig(
                type=ptype,
                webhook_url_env=str(pd.get("webhook_url_env") or "LANEBOX_WEBHOOK_URL").strip(),
                secret_env=str(pd.get("secret_env") or "").strip(),
                events=_as_str_list(
                    pd.get("events"),
                    ("deploy_failed", "container_abnormal", "ttl_expiring", "merged_auto_teardown", "host_resource_low"),
                ),
            )
        )
    notifications = NotificationsConfig(
        warn_ttl_hours=max(1, min(72, int(nt_raw.get("warn_ttl_hours") or 4))),
        resource_cooldown_sec=max(60, min(86400, int(nt_raw.get("resource_cooldown_sec") or 7200))),
        providers=tuple(providers_out),
    )

    pl_raw = _as_dict(raw.get("plugins"), "plugins")
    pl_modules = _as_str_list(pl_raw.get("modules"), ())
    for mod_name in pl_modules:
        if not all(part.isidentifier() for part in mod_name.split(".")):
            raise ValueError(f"invalid plugins.modules entry: {mod_name!r}")
    pl_head = _as_str_list(pl_raw.get("extra_head_scripts"), ())
    pl_body = _as_str_list(pl_raw.get("extra_body_scripts"), ())
    pl_dash = _as_str_list(pl_raw.get("extra_dashboard_scripts"), ())
    pl_inc = _as_str_list(pl_raw.get("extra_nginx_includes"), ())
    for s_val, ctx_k in (
        *[(x, "extra_head_scripts") for x in pl_head],
        *[(x, "extra_body_scripts") for x in pl_body],
        *[(x, "extra_dashboard_scripts") for x in pl_dash],
        *[(x, "extra_nginx_includes") for x in pl_inc],
    ):
        if any(ch.isspace() or ch in "'\"<>;\r\n" for ch in s_val):
            raise ValueError(f"unsafe characters in plugins.{ctx_k}: {s_val!r}")
    plugins_cfg = PluginsConfig(
        modules=pl_modules,
        extra_head_scripts=pl_head,
        extra_body_scripts=pl_body,
        extra_dashboard_scripts=pl_dash,
        extra_nginx_includes=pl_inc,
    )

    return LaneBoxConfig(
        project=project,
        routing=routing,
        security=security,
        cluster=cluster,
        backend_services=be_map,
        frontend_services=fe_map,
        adapters=adapters_out,
        notifications=notifications,
        plugins=plugins_cfg,
    )


def load_config(path: Path) -> LaneBoxConfig:
    """Load and validate a `lanebox.yaml` file."""
    raw_text = path.read_text(encoding="utf-8")
    parsed = parse_yaml(raw_text)
    return validate_config_dict(parsed)


def default_xmx_for_service(cfg: LaneBoxConfig, service: str) -> str:
    """Return configured default JVM `-Xmx` for a backend service."""
    spec = cfg.backend_services.get(service)
    if spec is not None and spec.default_xmx:
        return spec.default_xmx
    return "1024m"


def service_default_xmx_map(cfg: LaneBoxConfig) -> dict[str, str]:
    """Return `{service: default_xmx}` mapping across all configured backend services."""
    return {name: spec.default_xmx for name, spec in sorted(cfg.backend_services.items())}
