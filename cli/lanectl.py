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


def _detect_local_git_plan(repo_dir: Path, custom_tag: str | None) -> dict:
    branch = subprocess.run(["git", "-C", str(repo_dir), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    sha = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(repo_dir), "status", "--porcelain"], capture_output=True, text=True).stdout.strip())
    sql_re = re.compile(r"(\.sql$|/db/migration/|liquibase|flyway)", re.IGNORECASE)
    sql_hits: set[str] = set()
    for base_cand in ("origin/main", "main", "origin/master", "master"):
        if subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--verify", "--quiet", base_cand], capture_output=True).returncode == 0:
            diff_out = subprocess.run(["git", "-C", str(repo_dir), "diff", "--name-only", f"{base_cand}...HEAD"], capture_output=True, text=True).stdout
            for ln in diff_out.splitlines():
                if ln.strip() and sql_re.search(ln.strip()):
                    sql_hits.add(ln.strip())
            break
    tag = normalize_tag(custom_tag or branch or sha or "lane")
    return {"repo": str(repo_dir), "branch": branch or "(detached)", "sha": sha, "dirty": dirty, "tag": tag, "sql_changes": sorted(sql_hits)}


def cmd_plan(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo or ".").expanduser().resolve()
    info = _detect_local_git_plan(repo_dir, args.tag)
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"repo={info['repo']} | branch={info['branch']} ({info['sha']}) | tag={info['tag']} | dirty={info['dirty']}")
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
    data = api_call(url, token, "POST", "/api/v1/smoke", body=payload, timeout=max(20, int(args.timeout or 15) + 10))
    ok = bool(data.get("ok"))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"SMOKE {'PASS' if ok else 'FAIL'} | {data.get('method')} {data.get('url')} | http={data.get('http_status')} | {data.get('latency_ms')}ms")
    return 0 if ok else 1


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

    p_smk = sub.add_parser("smoke", help="Probe lane ingress URL")
    p_smk.add_argument("--tag", required=True)
    p_smk.add_argument("--path", required=True)
    p_smk.add_argument("--method", default="GET", choices=["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"])
    p_smk.add_argument("--header", action="append")
    p_smk.add_argument("--body")
    p_smk.add_argument("--timeout", type=float, default=15.0)
    p_smk.add_argument("--json", action="store_true")
    p_smk.set_defaults(func=cmd_smoke)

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
