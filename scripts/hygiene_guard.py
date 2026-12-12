#!/usr/bin/env python3
"""Repository hygiene guard: detects leaked secrets, real webhook URLs, non-example emails, and optional blocklist terms."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".jar", ".class", ".zip", ".gz", ".db",
}
SKIP_PREFIXES = (".git/", "data/", "worktrees/")

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github-pat", re.compile(r"\b" + "ghp_" + r"[A-Za-z0-9]{20,}\b")),
    ("gitlab-pat", re.compile(r"\b" + "glpat-" + r"[A-Za-z0-9_-]{16,}\b")),
    ("api-key-sk", re.compile(r"\b" + "sk-" + r"[A-Za-z0-9]{24,}\b")),
    ("legacy-gray-tok", re.compile(r"\b" + "bgt_" + r"[A-Za-z0-9]{16,}\b")),
    ("live-lanebox-tok", re.compile(r"\b" + "lbt_" + r"[A-Za-z0-9]{20,}\b")),
    ("feishu-webhook", re.compile(r"https?://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]{8,}")),
    ("slack-webhook", re.compile(r"https?://hooks\.slack\.com/services/[A-Za-z0-9/_-]{12,}")),
    ("dingtalk-webhook", re.compile(r"https?://oapi\.dingtalk\.com/robot/send\?access_token=[A-Za-z0-9]{10,}")),
    ("wecom-webhook", re.compile(r"https?://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9-]{8,}")),
]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
ALLOWED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "example.test",
    "lane.example.test",
    "users.noreply.github.com",
}


def _iter_repo_files() -> list[Path]:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        candidates = [REPO_ROOT / ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    else:
        candidates = [p for p in REPO_ROOT.rglob("*") if p.is_file()]

    files: list[Path] = []
    for p in sorted(candidates):
        if not p.is_file():
            continue
        rel = p.relative_to(REPO_ROOT).as_posix()
        if any(rel.startswith(pref) for pref in SKIP_PREFIXES):
            continue
        if p.suffix.lower() in SKIP_EXTS:
            continue
        files.append(p)
    return files


def _load_extra_blocklist() -> list[str]:
    terms: list[str] = []
    env_raw = os.environ.get("LANEBOX_FORBIDDEN_TERMS", "")
    for item in env_raw.split(","):
        t = item.strip()
        if t:
            terms.append(t)
    local_file = REPO_ROOT / ".hygiene-blocklist.local"
    if local_file.is_file():
        for line in local_file.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                terms.append(s)
    return terms


def main() -> int:
    findings: list[str] = []
    block_terms = _load_extra_blocklist()
    self_rel = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()

    for file_path in _iter_repo_files():
        rel = file_path.relative_to(REPO_ROOT).as_posix()
        try:
            content = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for name, rx in SECRET_PATTERNS:
            if rel == self_rel:
                continue
            if rx.search(content):
                findings.append(f"[{name}] potential secret pattern matched in {rel}")

        if rel != "LICENSE":
            for m in EMAIL_RE.finditer(content):
                domain = m.group(1).lower()
                if domain not in ALLOWED_EMAIL_DOMAINS and not domain.endswith(".example.test"):
                    findings.append(f"[non-example-email] {m.group(0)} in {rel}")

        lower_content = content.lower()
        for term in block_terms:
            if term.lower() in lower_content:
                findings.append(f"[blocklist-term] {term!r} found in {rel}")

    if findings:
        print("Hygiene check FAILED:", file=sys.stderr)
        for f in findings:
            print(f"  - {f}", file=sys.stderr)
        return 1

    print(f"Hygiene check OK ({len(_iter_repo_files())} files scanned).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
