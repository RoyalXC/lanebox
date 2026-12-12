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


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    base_domain: str
    upstream_gateway: str
    smoke_ingress_base: str
    default_entry_path: str = "/"
    ttl_days: int = 3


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


@dataclass(frozen=True)
class FrontendServiceConfig:
    name: str
    repo_url: str
    builder: str = "pnpm_dist"
    inject_overlay: bool = True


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
class LaneBoxConfig:
    project: ProjectConfig
    routing: RoutingConfig
    security: SecurityConfig
    cluster: ClusterConfig
    backend_services: dict[str, BackendServiceConfig] = field(default_factory=dict)
    frontend_services: dict[str, FrontendServiceConfig] = field(default_factory=dict)
    adapters: dict[str, dict[str, Any]] = field(default_factory=dict)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)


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
    project = ProjectConfig(
        name=str(proj_raw.get("name") or "lanebox").strip(),
        base_domain=base_domain,
        upstream_gateway=upstream_gw,
        smoke_ingress_base=smoke_base,
        default_entry_path=entry_path,
        ttl_days=ttl_days,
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
    if auth_mode not in {"local_token", "header_proxy", "oidc"}:
        raise ValueError(f"unsupported security.auth_mode: {auth_mode!r}")
    cidrs_raw = _as_str_list(sec_raw.get("trusted_internal_cidrs"), ())
    for cidr in cidrs_raw:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError(f"invalid security.trusted_internal_cidrs entry {cidr!r}: {exc}") from exc
    security = SecurityConfig(
        auth_mode=auth_mode,
        admin_token_env=str(sec_raw.get("admin_token_env") or "LANEBOX_ADMIN_TOKEN").strip(),
        enable_local_ca=bool(sec_raw.get("enable_local_ca", True)),
        trusted_internal_cidrs=cidrs_raw,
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

    return LaneBoxConfig(
        project=project,
        routing=routing,
        security=security,
        cluster=cluster,
        backend_services=be_map,
        frontend_services=fe_map,
        adapters=adapters_out,
        notifications=notifications,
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
