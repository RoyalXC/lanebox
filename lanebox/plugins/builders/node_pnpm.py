"""Node/pnpm frontend build runner with lockfile hash install skipping."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shlex
import subprocess
from typing import Any, Callable


def compute_lockfile_hash(workspace_dir: Path) -> str:
    """Compute stable SHA-256 over Node package manifests and lockfiles."""
    h = hashlib.sha256()
    found = False
    for name in ("package.json", "pnpm-lock.yaml", "package-lock.json", "yarn.lock"):
        fp = workspace_dir / name
        if fp.is_file():
            found = True
            h.update(name.encode("utf-8"))
            h.update(b"\0")
            h.update(fp.read_bytes())
    return h.hexdigest() if found else ""


def should_install_deps(workspace_dir: Path, prev_hash: str = "", *, force_clean: bool = False) -> tuple[bool, str]:
    """Return `(needs_install, current_hash)` avoiding unnecessary `pnpm install`."""
    cur_hash = compute_lockfile_hash(workspace_dir)
    if force_clean:
        return True, cur_hash
    if not (workspace_dir / "node_modules").is_dir():
        return True, cur_hash
    if not prev_hash or (cur_hash and cur_hash != prev_hash):
        return True, cur_hash
    return False, cur_hash


class PnpmBuildRunner:
    """Implements `BuildRunner` for frontend static builds."""

    name = "pnpm_dist"

    def __init__(
        self,
        *,
        build_script: str = "build",
        frozen_lockfile: bool = True,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.build_script = build_script
        self.frozen_lockfile = frozen_lockfile
        self._runner = runner

    def plan_commands(
        self,
        workspace_dir: Path,
        *,
        prev_hash: str = "",
        force_clean: bool = False,
    ) -> tuple[list[list[str]], str]:
        need_install, cur_hash = should_install_deps(workspace_dir, prev_hash=prev_hash, force_clean=force_clean)
        cmds: list[list[str]] = []
        if need_install:
            inst = ["pnpm", "install"]
            if self.frozen_lockfile and (workspace_dir / "pnpm-lock.yaml").is_file():
                inst.append("--frozen-lockfile")
            cmds.append(inst)
        cmds.append(["pnpm", "run", *shlex.split(self.build_script)])
        return cmds, cur_hash

    def build(
        self,
        *,
        service: str,
        branch: str,
        workspace_dir: str,
        force_clean: bool = False,
        prev_hash: str = "",
    ) -> dict[str, Any]:
        ws = Path(workspace_dir).resolve()
        cmds, cur_hash = self.plan_commands(ws, prev_hash=prev_hash, force_clean=force_clean)
        logs: list[str] = []
        for cmd in cmds:
            proc = self._runner(cmd, cwd=str(ws), capture_output=True, text=True, check=False)
            logs.append((proc.stdout or "") + "\n" + (proc.stderr or ""))
            if proc.returncode != 0:
                return {
                    "ok": False,
                    "builder": self.name,
                    "service": service,
                    "branch": branch,
                    "commands": cmds,
                    "lockfile_hash": cur_hash,
                    "returncode": proc.returncode,
                    "output_tail": "\n".join(logs)[-2000:],
                }
        dist_dir = ws / "dist"
        return {
            "ok": True,
            "builder": self.name,
            "service": service,
            "branch": branch,
            "commands": cmds,
            "lockfile_hash": cur_hash,
            "artifact_path": str(dist_dir) if dist_dir.is_dir() else str(ws),
            "output_tail": "\n".join(logs)[-2000:],
        }
