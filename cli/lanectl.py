#!/usr/bin/env python3
"""Zero-dependency CLI client for the LaneBox control plane (`lanectl`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "http://127.0.0.1:18099"


class CliError(RuntimeError):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def normalize_tag(raw: str) -> str:
    norm = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower())
    norm = re.sub(r"-{2,}", "-", norm).strip("-")
    if not norm:
        raise CliError(f"Tag {raw!r} cannot be normalized to a non-empty lane tag", exit_code=2)
    if len(norm) > 55:
        prefix = norm[:48].rstrip("-")
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:6]
        norm = f"{prefix}-{digest}" if prefix else digest
    return norm


def get_conn(url_override: str | None = None, *, require_token: bool = True) -> tuple[str, str]:
    base_url = (url_override or os.environ.get("LANEBOX_URL") or DEFAULT_URL).strip().rstrip("/")
    token = (os.environ.get("LANEBOX_TOKEN") or "").strip()
    if require_token and not token:
        raise CliError("LANEBOX_TOKEN is not set", exit_code=10)
    return base_url, token


def api_call(base_url: str, token: str, method: str, path: str, body: dict | None = None, timeout: int = 30) -> dict:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_bytes = None
    if body is not None:
        raw_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(f"{base_url}{path}", data=raw_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            return json.loads(text) if text.strip() else {}
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(err_raw).get("error") or err_raw
        except ValueError:
            detail = err_raw
        if exc.code in (401, 403):
            raise CliError(f"HTTP {exc.code} auth error: {detail}", exit_code=10) from exc
        if exc.code in (400, 404, 409):
            raise CliError(f"HTTP {exc.code}: {detail}", exit_code=2) from exc
        raise CliError(f"HTTP {exc.code}: {detail}", exit_code=1) from exc
    except urllib.error.URLError as exc:
        raise CliError(f"Connection failed to {base_url}: {exc.reason}", exit_code=1) from exc


def cmd_health(args: argparse.Namespace) -> int:
    url, _ = get_conn(args.url, require_token=False)
    data = api_call(url, "", "GET", "/api/v1/health")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"OK | project={data.get('project')} | domain={data.get('base_domain')} | version={data.get('version')}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    q = f"?tag={urllib.parse.quote(normalize_tag(args.tag))}" if args.tag else ""
    data = api_call(url, token, "GET", f"/api/v1/status{q}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Project: {data.get('project')} | Domain: {data.get('base_domain')} | Lanes: {len(data.get('lanes') or [])}")
        for ln in data.get("lanes") or []:
            print(f"  - {ln.get('tag')} | up={ln.get('running_count')} sleep={ln.get('sleeping_count')} abnormal={ln.get('abnormal_count')}")
    return 0


def cmd_lanes(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    q = f"?tag={urllib.parse.quote(normalize_tag(args.tag))}" if args.tag else ""
    data = api_call(url, token, "GET", f"/api/v1/lanes{q}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif args.tag:
        for row in data.get("services_matrix") or []:
            print(f"  - {row.get('service')}: {row.get('route_mode')} ({row.get('health_state')})")
    else:
        for ln in data.get("lanes") or []:
            print(f"  - {ln.get('tag')} ({ln.get('url')})")
    return 0


def cmd_jobs(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    params = {}
    if args.status:
        params["status"] = args.status
    if args.service:
        params["service"] = args.service
    if args.tag:
        params["tag"] = normalize_tag(args.tag)
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    data = api_call(url, token, "GET", f"/api/v1/jobs{q}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        for j in data.get("jobs") or []:
            print(f"  - {j.get('job_id')} | {j.get('kind')} {j.get('service')} [{j.get('tag')}] | {j.get('status')}")
    return 0


def _detect_local_git_plan(repo_dir: Path, custom_tag: str | None) -> dict:
    branch = subprocess.run(["git", "-C", str(repo_dir), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    sha = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(repo_dir), "status", "--porcelain"], capture_output=True, text=True).stdout.strip())
    sql_re = re.compile(r"(\.sql$|/db/migration/|liquibase|flyway)", re.IGNORECASE)
    sql_hits: set[str] = set()
    behind_commits = 0
    for base_cand in ("origin/main", "main", "origin/master", "master"):
        if subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--verify", "--quiet", base_cand], capture_output=True).returncode == 0:
            diff_out = subprocess.run(["git", "-C", str(repo_dir), "diff", "--name-only", f"{base_cand}...HEAD"], capture_output=True, text=True).stdout
            for ln in diff_out.splitlines():
                if ln.strip() and sql_re.search(ln.strip()):
                    sql_hits.add(ln.strip())
            bh_out = subprocess.run(["git", "-C", str(repo_dir), "rev-list", "--count", f"HEAD..{base_cand}"], capture_output=True, text=True).stdout.strip()
            if bh_out.isdigit():
                behind_commits = int(bh_out)
            break
    tag = normalize_tag(custom_tag or branch or sha or "lane")
    return {
        "repo": str(repo_dir),
        "branch": branch or "(detached)",
        "sha": sha,
        "dirty": dirty,
        "tag": tag,
        "behind_base_commits": behind_commits,
        "sql_changes": sorted(sql_hits),
    }


def cmd_plan(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo or ".").expanduser().resolve()
    info = _detect_local_git_plan(repo_dir, args.tag)
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(
            f"repo={info['repo']} | branch={info['branch']} ({info['sha']}) | "
            f"tag={info['tag']} | behind={info['behind_base_commits']} | dirty={info['dirty']}"
        )
        if info["sql_changes"]:
            print(f"SQL/migration changes detected: {', '.join(info['sql_changes'])}")
    return 0


def cmd_renew(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    body: dict[str, object] = {"days": max(1, min(14, int(args.days or 3)))}
    if args.service:
        body["service"] = args.service
    data = api_call(url, token, "POST", f"/api/v1/lanes/{urllib.parse.quote(tag)}/renew", body=body)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Renewed tag={tag} +{data.get('days')}d ({len(data.get('renewed') or [])} instance(s))")
    return 0


def _sleep_wake(args: argparse.Namespace, action: str) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    if args.service:
        path = f"/api/v1/services/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/{action}"
    else:
        path = f"/api/v1/lanes/{urllib.parse.quote(tag)}/{action}"
    body: dict[str, object] = {"force": bool(getattr(args, "force", False))} if action == "wake" else {}
    data = api_call(url, token, "POST", path, body=body, timeout=60)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"{action.upper()} tag={tag}" + (f" service={args.service}" if args.service else ""))
    return 0 if data.get("ok", True) else 1


def cmd_logs(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    params: dict[str, object] = {"lines": int(args.lines or 120)}
    if args.level:
        params["level"] = args.level
    if args.q:
        params["q"] = args.q
    qstr = urllib.parse.urlencode(params)
    data = api_call(url, token, "GET", f"/api/v1/logs/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}?{qstr}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data.get("logs") or "")
    return 0


def cmd_logs_summary(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    data = api_call(url, token, "GET", f"/api/v1/logs/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/summary")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"{data.get('container')} | ERROR={data.get('error_count', 0)} | WARN={data.get('warn_count', 0)}")
        for item in data.get("top_errors") or []:
            print(f"  x{item.get('count')}: {item.get('signature')}")
    return 0


def cmd_smoke(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    hdrs: dict[str, str] = {}
    for item in args.header or []:
        if ":" not in item:
            raise CliError(f"--header must be Key:Value, got {item!r}", exit_code=2)
        k, v = item.split(":", 1)
        hdrs[k.strip()] = v.strip()
    payload: dict[str, object] = {
        "tag": tag,
        "path": args.path,
        "method": args.method,
        "timeout": float(args.timeout or 15.0),
    }
    if hdrs:
        payload["headers"] = hdrs
    if args.body is not None:
        payload["body"] = args.body
    if getattr(args, "verify_service", None):
        payload["verify_service"] = args.verify_service
    data = api_call(url, token, "POST", "/api/v1/smoke", body=payload, timeout=max(20, int(args.timeout or 15) + 10))
    ok = bool(data.get("ok"))
    lv = data.get("log_verification") or {}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        extra = ""
        if lv:
            extra = f" | log_trace={lv.get('matched')} ({lv.get('service')})"
        print(f"SMOKE {'PASS' if ok else 'FAIL'} | {data.get('method')} {data.get('url')} | http={data.get('http_status')} | {data.get('latency_ms')}ms{extra}")
    return 0 if ok else 1


def cmd_xxl_list(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    q = f"?q={urllib.parse.quote(args.q)}" if args.q else ""
    data = api_call(url, token, "GET", f"/api/v1/xxl/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/handlers{q}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        ex = data.get("executor") or {}
        print(f"Executor online={ex.get('online')} host={ex.get('host')}:{ex.get('port')}")
        for h in data.get("handlers") or []:
            print(f"  - {h.get('handler')} ({h.get('simple_class')}.{h.get('method')})")
    return 0


def cmd_xxl_trigger(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    data = api_call(
        url,
        token,
        "POST",
        f"/api/v1/xxl/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/trigger",
        body={
            "handler": args.handler,
            "params": args.param or "",
            "block_strategy": args.block_strategy,
            "timeout": int(args.job_timeout or 0),
        },
    )
    run = data.get("run") or {}
    if not args.wait:
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"Triggered run_id={run.get('run_id')} handler={run.get('handler')}")
        return 0

    from_line = 1
    deadline = time.monotonic() + float(args.timeout or 120.0)
    last: dict = {}
    while True:
        last = api_call(
            url,
            token,
            "GET",
            f"/api/v1/xxl/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/runs/{int(run['run_id'])}/log?from_line={from_line}",
        )
        chunk = str(last.get("log_content") or "")
        if chunk and not args.json:
            print(chunk)
        from_line = max(from_line, int(last.get("next_from_line") or from_line))
        st = ((last.get("run") or {}).get("status") or "").lower()
        if last.get("is_end") or st in ("succeeded", "failed", "timeout", "killed"):
            if args.json:
                print(json.dumps(last, ensure_ascii=False, indent=2))
            return 0 if st == "succeeded" else (4 if st == "killed" else 3)
        if time.monotonic() >= deadline:
            raise CliError("Timeout waiting for XXL-JOB completion", exit_code=5)
        time.sleep(1.0)


def cmd_xxl_log(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    data = api_call(
        url,
        token,
        "GET",
        f"/api/v1/xxl/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/runs/{int(args.run_id)}/log?from_line={int(args.from_line or 1)}",
    )
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data.get("log_content") or "")
    return 0


def cmd_xxl_kill(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    body: dict[str, object] = {}
    if args.handler:
        body["handler"] = args.handler
    if args.run_id:
        body["run_id"] = int(args.run_id)
    data = api_call(url, token, "POST", f"/api/v1/xxl/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}/kill", body=body)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Killed job_id={data.get('job_id')} handler={data.get('handler')}")
    return 0


def cmd_deploy(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    body: dict[str, object] = {
        "kind": args.kind,
        "service": args.service,
        "branch": args.branch,
        "if_running": args.if_running,
        "force_clean": bool(args.force_clean),
        "force_mem": bool(args.force_mem),
        "allow_main": bool(args.allow_main),
    }
    if args.tag:
        body["tag"] = normalize_tag(args.tag)
    if args.xmx:
        body["jvm_xmx"] = args.xmx
    if args.node_id:
        body["node_id"] = args.node_id
    data = api_call(url, token, "POST", "/api/v1/deploy", body=body)
    job = data.get("job") or {}
    if not args.wait:
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"Queued job_id={job.get('job_id')} target={job.get('service')} tag={job.get('tag')}")
        return 0

    job_id = str(job.get("job_id") or "")
    deadline = time.monotonic() + float(args.timeout or 300.0)
    last_stage = ""
    while True:
        res = api_call(url, token, "GET", f"/api/v1/jobs/{urllib.parse.quote(job_id)}")
        cur = res.get("job") or {}
        st = str(cur.get("status") or "").lower()
        stage = str(cur.get("stage") or "")
        if stage != last_stage and not args.json:
            print(f"[{job_id}] status={st} stage={stage}")
            last_stage = stage
        if st in ("succeeded", "failed", "cancelled"):
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif cur.get("failure_summary"):
                print(f"Summary: {cur.get('failure_summary')}", file=sys.stderr)
            return 0 if st == "succeeded" else (4 if st == "cancelled" else 3)
        if time.monotonic() >= deadline:
            raise CliError(f"Timeout waiting for deploy job {job_id}", exit_code=5)
        time.sleep(1.0)


def cmd_teardown(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    tag = normalize_tag(args.tag)
    if args.service:
        path = f"/api/v1/services/{urllib.parse.quote(args.service)}/{urllib.parse.quote(tag)}"
    else:
        path = f"/api/v1/lanes/{urllib.parse.quote(tag)}"
    data = api_call(url, token, "DELETE", path, timeout=60)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"Teardown complete for tag={tag}" + (f" service={args.service}" if args.service else ""))
    return 0


def cmd_nodes(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    q = "?refresh=1" if args.refresh else ""
    data = api_call(url, token, "GET", f"/api/v1/nodes{q}")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        for n in data.get("nodes") or []:
            print(
                f"  - {n.get('node_id')} ({n.get('ip')}) | healthy={n.get('healthy')} | "
                f"free_mem={n.get('mem_available_mb')}MB | containers={n.get('container_count')}/{n.get('max_containers')}"
            )
    return 0


def cmd_tokens(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    if args.action == "list":
        data = api_call(url, token, "GET", "/api/v1/tokens")
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            for t in data.get("tokens") or []:
                st = "revoked" if t.get("revoked_at") else "active"
                print(f"  - {t.get('token_id')} | {t.get('token_prefix')}... | {t.get('operator')} | {st} | {t.get('label')}")
        return 0
    if args.action == "issue":
        body: dict[str, object] = {}
        if args.operator:
            body["operator"] = args.operator
        if args.label:
            body["label"] = args.label
        data = api_call(url, token, "POST", "/api/v1/tokens", body=body)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            ti = data.get("token_info") or {}
            print(f"Issued token_id={ti.get('token_id')} operator={ti.get('operator')} token={ti.get('token')}")
        return 0
    if args.action == "revoke":
        if not args.token_id:
            raise CliError("--token-id is required for --action revoke", exit_code=2)
        data = api_call(url, token, "DELETE", f"/api/v1/tokens/{urllib.parse.quote(args.token_id)}")
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"Revoked token_id={args.token_id}")
        return 0
    raise CliError(f"Unsupported tokens action: {args.action}", exit_code=2)


def cmd_routes(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    data = api_call(url, token, "GET", "/api/v1/routes")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        routes = data.get("routes") or {}
        if not routes:
            print("No dynamic lane routes active.")
        for svc, mapping in sorted(routes.items()):
            for tag, target in sorted((mapping or {}).items()):
                print(f"  - {svc} [{tag}] -> {target}")
    return 0


def cmd_job_log(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    lines = max(1, min(2000, int(args.lines or 200)))
    data = api_call(
        url,
        token,
        "GET",
        f"/api/v1/jobs/{urllib.parse.quote(args.job_id)}/log?lines={lines}",
    )
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        job = data.get("job") or {}
        print(f"Job {job.get('job_id')} | status={job.get('status')} stage={job.get('stage')}")
        if data.get("logs"):
            print(data["logs"])
    return 0


def cmd_plugins(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    data = api_call(url, token, "GET", "/api/v1/plugins")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        for pl in data.get("plugins") or []:
            print(f"  - {pl.get('plugin_id')} ({pl.get('kind', 'plugin')}) enabled={pl.get('enabled')}")
        if data.get("loaded_modules"):
            print("Loaded modules:", ", ".join(data["loaded_modules"]))
    return 0


def cmd_gc(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    data = api_call(url, token, "POST", "/api/v1/gc", body={})
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        removed = len(data.get("removed") or [])
        freed_mb = round(int(data.get("freed_bytes") or 0) / (1024 * 1024), 2)
        print(f"Artifact GC complete: removed={removed} freed={freed_mb} MB")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    url, token = get_conn(args.url)
    svc = str(args.service).strip()
    tag = normalize_tag(args.tag)
    ep = f"/api/v1/config/{urllib.parse.quote(svc)}/{urllib.parse.quote(tag)}"
    if args.clear:
        data = api_call(url, token, "DELETE", ep)
    elif args.yaml_file or args.set:
        body: dict[str, Any] = {}
        if args.yaml_file:
            body["yaml"] = Path(args.yaml_file).expanduser().read_text(encoding="utf-8")
        if args.set:
            ov: dict[str, str] = {}
            for item in args.set:
                if "=" not in item:
                    raise CliError(f"Expected KEY=VALUE for --set, got {item!r}", exit_code=2)
                k, v = item.split("=", 1)
                ov[k.strip()] = v
            body["overrides"] = ov
        data = api_call(url, token, "POST", ep, body=body)
    else:
        data = api_call(url, token, "GET", ep)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        ov_map = data.get("overrides") or {}
        print(f"Config overrides for {svc} [{tag}]: {len(ov_map)} key(s)")
        for k, v in sorted(ov_map.items()):
            print(f"  {k} = {v}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lanectl", description="LaneBox CLI client")
    parser.add_argument("--url", help="Override LANEBOX_URL")
    sub = parser.add_subparsers(dest="command", required=True)

    p_h = sub.add_parser("health", help="Check control plane health")
    p_h.add_argument("--json", action="store_true")
    p_h.set_defaults(func=cmd_health)

    p_s = sub.add_parser("status", help="Inspect lanes and backend instances")
    p_s.add_argument("--tag")
    p_s.add_argument("--json", action="store_true")
    p_s.set_defaults(func=cmd_status)

    p_l = sub.add_parser("lanes", help="List lanes or routing matrix for a tag")
    p_l.add_argument("--tag")
    p_l.add_argument("--json", action="store_true")
    p_l.set_defaults(func=cmd_lanes)

    p_j = sub.add_parser("jobs", help="List deployment jobs")
    p_j.add_argument("--status")
    p_j.add_argument("--service")
    p_j.add_argument("--tag")
    p_j.add_argument("--json", action="store_true")
    p_j.set_defaults(func=cmd_jobs)

    p_p = sub.add_parser("plan", help="Inspect local Git repo branch and SQL diffs")
    p_p.add_argument("--repo", default=".")
    p_p.add_argument("--tag")
    p_p.add_argument("--json", action="store_true")
    p_p.set_defaults(func=cmd_plan)

    p_r = sub.add_parser("renew", help="Extend TTL for a lane or service")
    p_r.add_argument("--tag", required=True)
    p_r.add_argument("--days", type=int, default=3)
    p_r.add_argument("--service")
    p_r.add_argument("--json", action="store_true")
    p_r.set_defaults(func=cmd_renew)

    p_slp = sub.add_parser("sleep", help="Sleep a service or whole lane to free memory")
    p_slp.add_argument("--tag", required=True)
    p_slp.add_argument("--service")
    p_slp.add_argument("--json", action="store_true")
    p_slp.set_defaults(func=lambda a: _sleep_wake(a, "sleep"))

    p_wk = sub.add_parser("wake", help="Wake a sleeping service or whole lane")
    p_wk.add_argument("--tag", required=True)
    p_wk.add_argument("--service")
    p_wk.add_argument("--force", action="store_true")
    p_wk.add_argument("--json", action="store_true")
    p_wk.set_defaults(func=lambda a: _sleep_wake(a, "wake"))

    p_lg = sub.add_parser("logs", help="Fetch filtered container logs")
    p_lg.add_argument("--service", required=True)
    p_lg.add_argument("--tag", required=True)
    p_lg.add_argument("--level", choices=["ERROR", "WARN"])
    p_lg.add_argument("--q")
    p_lg.add_argument("--lines", type=int, default=120)
    p_lg.add_argument("--json", action="store_true")
    p_lg.set_defaults(func=cmd_logs)

    p_lgs = sub.add_parser("logs-summary", help="Aggregate ERROR/WARN counts and Top error signatures")
    p_lgs.add_argument("--service", required=True)
    p_lgs.add_argument("--tag", required=True)
    p_lgs.add_argument("--json", action="store_true")
    p_lgs.set_defaults(func=cmd_logs_summary)

    p_smk = sub.add_parser("smoke", help="Probe lane ingress URL")
    p_smk.add_argument("--tag", required=True)
    p_smk.add_argument("--path", required=True)
    p_smk.add_argument("--method", default="GET", choices=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
    p_smk.add_argument("--header", action="append")
    p_smk.add_argument("--body")
    p_smk.add_argument("--verify-service", help="Correlate response trace_id in container logs for this service")
    p_smk.add_argument("--timeout", type=float, default=15.0)
    p_smk.add_argument("--json", action="store_true")
    p_smk.set_defaults(func=cmd_smoke)

    p_xl = sub.add_parser("xxl-list", help="List @XxlJob handlers and executor status")
    p_xl.add_argument("--service", required=True)
    p_xl.add_argument("--tag", required=True)
    p_xl.add_argument("--q")
    p_xl.add_argument("--json", action="store_true")
    p_xl.set_defaults(func=cmd_xxl_list)

    p_xt = sub.add_parser("xxl-trigger", help="Directly trigger a @XxlJob handler on a lane container")
    p_xt.add_argument("--service", required=True)
    p_xt.add_argument("--tag", required=True)
    p_xt.add_argument("--handler", required=True)
    p_xt.add_argument("--param", default="")
    p_xt.add_argument("--block-strategy", default="SERIAL_EXECUTION", choices=["SERIAL_EXECUTION", "DISCARD_LATER", "COVER_EARLY"])
    p_xt.add_argument("--job-timeout", type=int, default=0)
    p_xt.add_argument("--wait", action="store_true")
    p_xt.add_argument("--timeout", type=float, default=120.0)
    p_xt.add_argument("--json", action="store_true")
    p_xt.set_defaults(func=cmd_xxl_trigger)

    p_xlg = sub.add_parser("xxl-log", help="Fetch XXL-JOB run log")
    p_xlg.add_argument("--service", required=True)
    p_xlg.add_argument("--tag", required=True)
    p_xlg.add_argument("--run-id", type=int, required=True)
    p_xlg.add_argument("--from-line", type=int, default=1)
    p_xlg.add_argument("--json", action="store_true")
    p_xlg.set_defaults(func=cmd_xxl_log)

    p_xk = sub.add_parser("xxl-kill", help="Kill running XXL-JOB handler")
    p_xk.add_argument("--service", required=True)
    p_xk.add_argument("--tag", required=True)
    p_xk.add_argument("--handler")
    p_xk.add_argument("--run-id", type=int)
    p_xk.add_argument("--json", action="store_true")
    p_xk.set_defaults(func=cmd_xxl_kill)

    p_dp = sub.add_parser("deploy", help="Submit a service deployment into a swimlane")
    p_dp.add_argument("--service", required=True)
    p_dp.add_argument("--branch", required=True)
    p_dp.add_argument("--kind", default="backend", choices=["backend", "frontend"])
    p_dp.add_argument("--tag")
    p_dp.add_argument("--xmx")
    p_dp.add_argument("--node-id")
    p_dp.add_argument("--if-running", default="queue", choices=["queue", "reject", "supersede"])
    p_dp.add_argument("--force-clean", action="store_true")
    p_dp.add_argument("--force-mem", action="store_true")
    p_dp.add_argument("--allow-main", action="store_true")
    p_dp.add_argument("--wait", action="store_true")
    p_dp.add_argument("--timeout", type=float, default=300.0)
    p_dp.add_argument("--json", action="store_true")
    p_dp.set_defaults(func=cmd_deploy)

    p_td = sub.add_parser("teardown", help="Remove containers and state for a lane or single service")
    p_td.add_argument("--tag", required=True)
    p_td.add_argument("--service")
    p_td.add_argument("--json", action="store_true")
    p_td.set_defaults(func=cmd_teardown)

    p_nd = sub.add_parser("nodes", help="Inspect worker node free memory and container headroom")
    p_nd.add_argument("--refresh", action="store_true")
    p_nd.add_argument("--json", action="store_true")
    p_nd.set_defaults(func=cmd_nodes)

    p_tk = sub.add_parser("tokens", help="List, issue, or revoke personal API tokens")
    p_tk.add_argument("--action", default="list", choices=["list", "issue", "revoke"])
    p_tk.add_argument("--operator")
    p_tk.add_argument("--label", default="")
    p_tk.add_argument("--token-id")
    p_tk.add_argument("--json", action="store_true")
    p_tk.set_defaults(func=cmd_tokens)

    p_rt = sub.add_parser("routes", help="Inspect dynamic service-to-lane route snapshot")
    p_rt.add_argument("--json", action="store_true")
    p_rt.set_defaults(func=cmd_routes)

    p_jl = sub.add_parser("job-log", help="Fetch persistent deployment job log")
    p_jl.add_argument("--job-id", required=True)
    p_jl.add_argument("--lines", type=int, default=200)
    p_jl.add_argument("--json", action="store_true")
    p_jl.set_defaults(func=cmd_job_log)

    p_pl = sub.add_parser("plugins", help="List built-in and dynamically loaded plugins")
    p_pl.add_argument("--json", action="store_true")
    p_pl.set_defaults(func=cmd_plugins)

    p_gc = sub.add_parser("gc", help="Run artifact disk quota garbage collection (admin only)")
    p_gc.add_argument("--json", action="store_true")
    p_gc.set_defaults(func=cmd_gc)

    p_cfg = sub.add_parser("config", help="Get, set, or clear Spring Config overrides for a lane service")
    p_cfg.add_argument("--service", required=True)
    p_cfg.add_argument("--tag", required=True)
    p_cfg.add_argument("--yaml-file", help="YAML file containing Spring overrides")
    p_cfg.add_argument("--set", action="append", help="Set KEY=VALUE override (repeatable)")
    p_cfg.add_argument("--clear", action="store_true", help="Delete all overrides for this service+tag")
    p_cfg.add_argument("--json", action="store_true")
    p_cfg.set_defaults(func=cmd_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
