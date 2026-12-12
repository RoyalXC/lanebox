"""Swimlane aggregation, routing matrix construction, and TTL renewal."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any

from ..config import LaneBoxConfig, default_xmx_for_service
from ..store.instances_repo import InstancesRepo
from ..store.sqlite_store import SQLiteStore
from .smoke_probe import TAG_SAFE_RE


def _parse_iso(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s or s == "permanent":
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def build_lanes_summary(cfg: LaneBoxConfig, instances: dict[str, Any]) -> list[dict[str, Any]]:
    """Aggregate backend and frontend instances grouped by lane tag."""
    lanes: dict[str, dict[str, Any]] = {}
    backend_map = instances.get("backend") or {}
    frontend_map = instances.get("frontend") or {}

    def _ensure_lane(tag: str) -> dict[str, Any]:
        entry = lanes.get(tag)
        if entry is None:
            entry = {
                "tag": tag,
                "url": f"https://{tag}.{cfg.project.base_domain}{cfg.project.default_entry_path}",
                "operators": set(),
                "backends": [],
                "frontend": None,
                "running_count": 0,
                "sleeping_count": 0,
                "abnormal_count": 0,
                "sql_changes_count": 0,
                "earliest_expires_at": "",
            }
            lanes[tag] = entry
        return entry

    for meta in backend_map.values():
        if not isinstance(meta, dict):
            continue
        tag = str(meta.get("tag") or "").strip()
        if not tag or tag == "baseline":
            continue
        lane = _ensure_lane(tag)
        lane["backends"].append(meta)
        op = str(meta.get("operator") or "").strip()
        if op:
            lane["operators"].add(op)
        status = str(meta.get("container_status") or "unknown")
        is_up = status.lower().startswith("up")
        is_sleeping = bool(meta.get("sleeping")) and not is_up
        if is_up:
            lane["running_count"] += 1
        elif is_sleeping:
            lane["sleeping_count"] += 1
        else:
            lane["abnormal_count"] += 1
        lane["sql_changes_count"] += len(meta.get("sql_changes") or [])
        exp = str(meta.get("expires_at") or "")
        _update_earliest(lane, exp)

    for tag, fmeta in frontend_map.items():
        if not isinstance(fmeta, dict) or not tag or tag == "baseline":
            continue
        lane = _ensure_lane(tag)
        lane["frontend"] = fmeta
        op = str(fmeta.get("operator") or "").strip()
        if op:
            lane["operators"].add(op)
        _update_earliest(lane, str(fmeta.get("expires_at") or ""))

    out: list[dict[str, Any]] = []
    for tag in sorted(lanes):
        item = lanes[tag]
        item["operators"] = sorted(item["operators"])
        out.append(item)
    return out


def _update_earliest(lane: dict[str, Any], exp: str) -> None:
    dt = _parse_iso(exp)
    if dt is None:
        return
    cur = _parse_iso(lane.get("earliest_expires_at") or "")
    if cur is None or dt < cur:
        lane["earliest_expires_at"] = exp


def build_lane_matrix(cfg: LaneBoxConfig, instances: dict[str, Any], tag: str) -> dict[str, Any]:
    """Compute service-by-service routing matrix (lane hit vs baseline fallback) for a tag."""
    clean_tag = str(tag or "").strip()
    if clean_tag.lower() == "baseline":
        clean_tag = ""

    backend_map = instances.get("backend") or {}
    frontend_map = instances.get("frontend") or {}

    all_tags = sorted(
        {
            str(m.get("tag")).strip()
            for m in backend_map.values()
            if isinstance(m, dict) and m.get("tag") and m.get("tag") != "baseline"
        }
        | {t for t in frontend_map if t and t != "baseline"}
    )

    known_services = sorted(
        set(cfg.backend_services.keys())
        | {
            str(m.get("service"))
            for m in backend_map.values()
            if isinstance(m, dict) and clean_tag and m.get("tag") == clean_tag and m.get("service")
        }
    )

    matrix: list[dict[str, Any]] = []
    lane_services: list[dict[str, Any]] = []
    for svc in known_services:
        meta = backend_map.get(f"{svc}:{clean_tag}") if clean_tag else None
        if clean_tag and isinstance(meta, dict):
            cstatus = str(meta.get("container_status") or "unknown")
            is_up = cstatus.lower().startswith("up")
            is_sleeping = bool(meta.get("sleeping")) and not is_up
            health = "running" if is_up else ("sleeping" if is_sleeping else "abnormal")
            row = {
                "service": svc,
                "tag": clean_tag,
                "route_mode": "lane",
                "health_state": health,
                "container_status": "sleeping" if is_sleeping else cstatus,
                "sleeping": is_sleeping,
                "branch": str(meta.get("branch") or ""),
                "commit": str(meta.get("commit") or ""),
                "jvm_xmx": str(meta.get("jvm_xmx") or default_xmx_for_service(cfg, svc)),
                "node_id": str(meta.get("node_id") or ""),
                "http_port": int(meta.get("http_port") or 0),
                "sql_changes": list(meta.get("sql_changes") or []),
                "expires_at": str(meta.get("expires_at") or ""),
                "failure_snippet": str(meta.get("failure_snippet") or ""),
            }
            matrix.append(row)
            lane_services.append(row)
        else:
            matrix.append(
                {
                    "service": svc,
                    "tag": clean_tag,
                    "route_mode": "baseline",
                    "health_state": "baseline",
                    "container_status": "baseline-fallback",
                    "sleeping": False,
                    "branch": "",
                    "commit": "",
                    "jvm_xmx": "",
                    "node_id": "",
                    "http_port": 0,
                    "sql_changes": [],
                    "expires_at": "",
                    "failure_snippet": "",
                }
            )

    fmeta = frontend_map.get(clean_tag) if clean_tag else frontend_map.get("baseline")
    has_front = bool(clean_tag and isinstance(frontend_map.get(clean_tag), dict))
    front_info = {
        "tag": clean_tag or "baseline",
        "source": "version" if has_front else ("baseline-fallback" if clean_tag else "baseline"),
        "branch": str((fmeta or {}).get("branch") or ("main" if not clean_tag else "")),
        "commit": str((fmeta or {}).get("commit") or ""),
        "expires_at": "permanent" if not has_front else str((fmeta or {}).get("expires_at") or ""),
        "url": f"https://{(clean_tag or 'baseline')}.{cfg.project.base_domain}{cfg.project.default_entry_path}",
    }
    return {
        "ok": True,
        "tag": clean_tag,
        "lane_header": cfg.routing.lane_header,
        "all_tags": all_tags,
        "frontend": front_info,
        "lane_services": lane_services,
        "services_matrix": matrix,
    }


def renew_lane_ttl(
    cfg: LaneBoxConfig,
    repo: InstancesRepo,
    store: SQLiteStore,
    tag: str,
    *,
    days: int = 3,
    service: str | None = None,
    operator: str = "unknown",
    auth_source: str = "local_token",
) -> tuple[int, dict[str, Any]]:
    """Extend `expires_at` for a service or an entire lane within `[1, 14]` days cap."""
    clean_tag = str(tag or "").strip()
    if not clean_tag or clean_tag == "baseline" or not TAG_SAFE_RE.fullmatch(clean_tag):
        return int(HTTPStatus.BAD_REQUEST), {"error": f"invalid or protected tag: {clean_tag}"}

    clean_svc = str(service or "").strip() or None
    if clean_svc and clean_svc not in cfg.backend_services:
        return int(HTTPStatus.BAD_REQUEST), {"error": f"unknown service: {clean_svc}"}

    try:
        add_days = max(1, min(14, int(days or 3)))
    except (TypeError, ValueError):
        return int(HTTPStatus.BAD_REQUEST), {"error": "days must be an integer between 1 and 14"}

    now_dt = datetime.now(timezone.utc)
    max_dt = now_dt + timedelta(days=14)
    renewed: list[dict[str, str]] = []

    def _mutate(state: dict[str, Any]) -> None:
        for meta in (state.get("backend") or {}).values():
            if not isinstance(meta, dict) or meta.get("tag") != clean_tag:
                continue
            svc_name = str(meta.get("service") or "")
            if clean_svc and svc_name != clean_svc:
                continue
            old_exp = str(meta.get("expires_at") or "")
            old_dt = _parse_iso(old_exp)
            base_dt = max(now_dt, old_dt) if old_dt is not None else now_dt
            new_dt = min(max_dt, base_dt + timedelta(days=add_days))
            new_exp = new_dt.isoformat(timespec="seconds")
            meta["expires_at"] = new_exp
            renewed.append(
                {
                    "kind": "backend",
                    "target": svc_name,
                    "tag": clean_tag,
                    "old_expires_at": old_exp,
                    "new_expires_at": new_exp,
                }
            )
        if not clean_svc:
            fmeta = (state.get("frontend") or {}).get(clean_tag)
            if isinstance(fmeta, dict):
                old_exp = str(fmeta.get("expires_at") or "")
                old_dt = _parse_iso(old_exp)
                base_dt = max(now_dt, old_dt) if old_dt is not None else now_dt
                new_dt = min(max_dt, base_dt + timedelta(days=add_days))
                new_exp = new_dt.isoformat(timespec="seconds")
                fmeta["expires_at"] = new_exp
                renewed.append(
                    {
                        "kind": "frontend",
                        "target": str(fmeta.get("service") or "frontend"),
                        "tag": clean_tag,
                        "old_expires_at": old_exp,
                        "new_expires_at": new_exp,
                    }
                )

    repo.update(_mutate)
    if not renewed:
        return int(HTTPStatus.NOT_FOUND), {"error": f"no lane instances found for {clean_svc or clean_tag}"}

    store.clear_notification_dedup_prefix(f"ttl_expiring:{clean_tag}:")
    store.record_audit(
        operator,
        "ttl_renew",
        target=clean_svc or "lane",
        tag=clean_tag,
        result="succeeded",
        detail=f"extended +{add_days}d ({len(renewed)} instance(s))",
        auth_source=auth_source,
    )
    return int(HTTPStatus.OK), {
        "ok": True,
        "tag": clean_tag,
        "service": clean_svc or "",
        "days": add_days,
        "renewed": renewed,
    }
