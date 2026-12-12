"""ABI-guarded incremental fast-patch builder for Spring Boot fat JARs."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
from typing import Any, Callable, Iterable
import zipfile

from .maven import MavenBuildRunner, find_target_jar

_IGNORED_EXACT_NAMES = frozenset(
    {"readme.md", "agents.md", "claude.md", ".gitignore", ".gitattributes", ".editorconfig", "makefile"}
)
_IGNORED_PREFIXES = ("docs/", "doc/", ".github/", ".gitlab/", ".idea/", ".vscode/", "__pycache__/")
_IGNORED_EXTS = (".md", ".txt", ".sh", ".py")
_SENSITIVE_FILENAMES = frozenset(
    {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}
)
_BLOCKED_SEGMENTS = frozenset(
    {
        "entity",
        "entities",
        "dto",
        "vo",
        "bo",
        "po",
        "model",
        "models",
        "enums",
        "enum",
        "constant",
        "constants",
        "event",
        "events",
        "api",
        "facade",
        "sdk",
    }
)
_BLOCKED_MODULE_SUFFIXES = ("-api", "-client", "-common", "-facade", "-sdk")


def analyze_fast_patch_eligibility(changed_files: Iterable[str]) -> tuple[bool, str]:
    """Check whether changed files are safe for an ABI-preserving incremental JAR patch."""
    effective: list[str] = []
    for raw in changed_files:
        norm = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not norm:
            continue
        low = norm.lower()
        name = Path(low).name
        if name in _IGNORED_EXACT_NAMES or low.startswith(_IGNORED_PREFIXES) or low.endswith(_IGNORED_EXTS):
            continue
        effective.append(norm)

    if not effective:
        return False, "no code or resource changes eligible for fast patch"

    for norm in effective:
        low = norm.lower()
        parts = low.split("/")
        name = parts[-1]
        if name in _SENSITIVE_FILENAMES or low.endswith(".sql"):
            return False, f"full build required due to {norm}"
        if name.startswith("application") and name.endswith((".yml", ".yaml", ".properties")):
            return False, f"full build required due to config change {norm}"
        if len(parts) > 1 and parts[0].endswith(_BLOCKED_MODULE_SUFFIXES):
            return False, f"full build required due to shared contract module {parts[0]}"
        for seg in parts[:-1]:
            if seg in _BLOCKED_SEGMENTS:
                return False, f"full build required due to shared contract package segment '{seg}' in {norm}"

    return True, "eligible"


def patch_spring_boot_jar(
    base_jar: Path,
    compiled_classes_dirs: Iterable[Path],
    output_jar: Path,
) -> dict[str, Any]:
    """Overlay `compiled_classes_dirs` into `BOOT-INF/classes/` while keeping `BOOT-INF/lib/` ZIP_STORED."""
    base = Path(base_jar).expanduser().resolve()
    out = Path(output_jar).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    replacements: dict[str, bytes] = {}
    for cls_dir in compiled_classes_dirs:
        cpath = Path(cls_dir).expanduser().resolve()
        if not cpath.is_dir():
            continue
        for item in sorted(cpath.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(cpath).as_posix()
            replacements[f"BOOT-INF/classes/{rel}"] = item.read_bytes()

    tmp_out = out.parent / f".{out.name}.tmp.{os.getpid()}"
    written: set[str] = set()
    replaced_count = 0

    try:
        with zipfile.ZipFile(base, "r") as zin, zipfile.ZipFile(tmp_out, "w") as zout:
            for info in zin.infolist():
                fname = info.filename
                if fname.endswith("/"):
                    continue
                if fname in replacements:
                    new_info = zipfile.ZipInfo(fname, date_time=info.date_time)
                    new_info.compress_type = (
                        zipfile.ZIP_STORED if info.compress_type == zipfile.ZIP_STORED else zipfile.ZIP_DEFLATED
                    )
                    zout.writestr(new_info, replacements[fname])
                    written.add(fname)
                    replaced_count += 1
                    continue

                raw_data = zin.read(fname)
                keep_stored = fname.startswith("BOOT-INF/lib/") or info.compress_type == zipfile.ZIP_STORED
                cp_info = zipfile.ZipInfo(fname, date_time=info.date_time)
                cp_info.external_attr = info.external_attr
                cp_info.compress_type = zipfile.ZIP_STORED if keep_stored else zipfile.ZIP_DEFLATED
                zout.writestr(cp_info, raw_data)

            for fname, data in sorted(replacements.items()):
                if fname in written:
                    continue
                zout.writestr(fname, data, compress_type=zipfile.ZIP_DEFLATED)
                replaced_count += 1

        os.replace(tmp_out, out)
    except Exception:
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        raise

    return {"patched_files": replaced_count, "output_jar": str(out)}


def _find_classes_dirs(workspace_dir: Path, build_args: str = "") -> list[Path]:
    tokens = shlex.split(build_args) if build_args.strip() else []
    roots: list[Path] = []
    for idx, tok in enumerate(tokens):
        if tok in ("-pl", "--projects") and idx + 1 < len(tokens):
            for mod in tokens[idx + 1].split(","):
                cand = workspace_dir / mod.strip().lstrip(":")
                if cand.is_dir():
                    roots.append(cand)
            break
    if not roots:
        roots = [workspace_dir]
    dirs: list[Path] = []
    for r in roots:
        for p in sorted(r.rglob("classes")):
            if p.is_dir() and p.parent.name == "target":
                dirs.append(p)
    return dirs


class FastPatchBuildRunner:
    """Implements `BuildRunner` with ABI-guarded incremental compile + fat JAR overlay, with full Maven fallback."""

    name = "maven_fast_patch"

    def __init__(
        self,
        *,
        build_args: str = "",
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.build_args = build_args
        self._runner = runner

    def _fallback_full(
        self,
        *,
        service: str,
        branch: str,
        workspace_dir: str,
        force_clean: bool,
        changed_files: Iterable[str],
        reason: str,
    ) -> dict[str, Any]:
        full = MavenBuildRunner(build_args=self.build_args, runner=self._runner).build(
            service=service,
            branch=branch,
            workspace_dir=workspace_dir,
            force_clean=force_clean,
            changed_files=changed_files,
        )
        full["mode"] = "full_fallback"
        full["fallback_reason"] = reason
        full["builder"] = self.name
        return full

    def build(
        self,
        *,
        service: str,
        branch: str,
        workspace_dir: str,
        tag: str = "",
        base_jar: str | Path | None = None,
        output_jar: str | Path | None = None,
        changed_files: Iterable[str] = (),
        force_clean: bool = False,
    ) -> dict[str, Any]:
        ws = Path(workspace_dir).resolve()
        prior = Path(base_jar).expanduser().resolve() if base_jar else find_target_jar(ws, self.build_args)

        if force_clean:
            return self._fallback_full(
                service=service,
                branch=branch,
                workspace_dir=workspace_dir,
                force_clean=True,
                changed_files=changed_files,
                reason="force_clean requested",
            )
        if prior is None or not prior.is_file():
            return self._fallback_full(
                service=service,
                branch=branch,
                workspace_dir=workspace_dir,
                force_clean=False,
                changed_files=changed_files,
                reason="no existing base JAR available for fast patch",
            )

        eligible, reason = analyze_fast_patch_eligibility(changed_files)
        if not eligible:
            return self._fallback_full(
                service=service,
                branch=branch,
                workspace_dir=workspace_dir,
                force_clean=False,
                changed_files=changed_files,
                reason=reason,
            )

        cmd = ["mvn", "-B", "-T", "1C", "-DskipTests", "compile"]
        if self.build_args.strip():
            cmd.extend(shlex.split(self.build_args.strip()))
        proc = self._runner(cmd, cwd=str(ws), capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return self._fallback_full(
                service=service,
                branch=branch,
                workspace_dir=workspace_dir,
                force_clean=False,
                changed_files=changed_files,
                reason="incremental compile failed; falling back to full package",
            )

        cls_dirs = _find_classes_dirs(ws, self.build_args)
        if not cls_dirs:
            return self._fallback_full(
                service=service,
                branch=branch,
                workspace_dir=workspace_dir,
                force_clean=False,
                changed_files=changed_files,
                reason="no target/classes directory found after compile",
            )

        dest = Path(output_jar).expanduser().resolve() if output_jar else (
            ws / ".lanebox-patched" / f"{service}-{tag or 'lane'}.jar"
        )
        patch_res = patch_spring_boot_jar(prior, cls_dirs, dest)
        return {
            "ok": True,
            "builder": self.name,
            "mode": "fast_patch",
            "service": service,
            "branch": branch,
            "command": cmd,
            "returncode": 0,
            "artifact_path": patch_res["output_jar"],
            "patched_files": patch_res["patched_files"],
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-2000:],
        }
