"""Maven build runner with automatic incremental vs clean selection."""

from __future__ import annotations

from pathlib import Path
import shlex
import subprocess
from typing import Any, Callable, Iterable


def build_maven_command(
    *,
    build_args: str = "",
    force_clean: bool = False,
    changed_files: Iterable[str] = (),
) -> list[str]:
    """Build deterministic Maven package command (`clean` only when forced or POM changed)."""
    needs_clean = force_clean or any(str(p).endswith("pom.xml") for p in changed_files)
    cmd = ["mvn", "-B", "-T", "1C", "-DskipTests"]
    if needs_clean:
        cmd.append("clean")
    cmd.append("package")
    if build_args.strip():
        cmd.extend(shlex.split(build_args.strip()))
    return cmd


def find_target_jar(workspace_dir: Path, build_args: str = "") -> Path | None:
    """Locate the primary runnable JAR produced by Maven under `target/`."""
    search_root = workspace_dir
    tokens = shlex.split(build_args) if build_args.strip() else []
    for idx, tok in enumerate(tokens):
        if tok in ("-pl", "--projects") and idx + 1 < len(tokens):
            mod = tokens[idx + 1].split(",")[0].strip().lstrip(":")
            candidate_dir = workspace_dir / mod
            if candidate_dir.is_dir():
                search_root = candidate_dir
            break

    jars = sorted(
        p
        for p in search_root.rglob("*.jar")
        if p.parent.name == "target"
        and not p.name.startswith("original-")
        and not p.name.endswith(("-sources.jar", "-javadoc.jar", "-tests.jar"))
    )
    if not jars:
        return None
    jars.sort(key=lambda p: p.stat().st_size, reverse=True)
    return jars[0]


class MavenBuildRunner:
    """Implements `BuildRunner` for Java Maven services."""

    name = "maven_jar"

    def __init__(
        self,
        *,
        build_args: str = "",
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.build_args = build_args
        self._runner = runner

    def build(
        self,
        *,
        service: str,
        branch: str,
        workspace_dir: str,
        force_clean: bool = False,
        changed_files: Iterable[str] = (),
    ) -> dict[str, Any]:
        ws = Path(workspace_dir).resolve()
        cmd = build_maven_command(
            build_args=self.build_args,
            force_clean=force_clean,
            changed_files=changed_files,
        )
        proc = self._runner(cmd, cwd=str(ws), capture_output=True, text=True, check=False)
        jar = find_target_jar(ws, self.build_args) if proc.returncode == 0 else None
        return {
            "ok": proc.returncode == 0,
            "builder": self.name,
            "service": service,
            "branch": branch,
            "command": cmd,
            "returncode": proc.returncode,
            "artifact_path": str(jar) if jar else "",
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-2000:],
        }
