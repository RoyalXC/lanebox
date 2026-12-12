"""Disk quota garbage collection for cached build artifacts while protecting active lanes."""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any, Iterable


def _entry_size(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for child in path.rglob("*"):
        if child.is_file():
            try:
                total += child.stat().st_size
            except OSError:
                continue
    return total


def _entry_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _remove_entry(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def prune_artifacts(
    artifacts_root: Path,
    *,
    active_paths: Iterable[Path | str] = (),
    max_per_service: int = 6,
    max_total_mb: int = 3072,
) -> dict[str, Any]:
    """Prune stale artifacts by per-service retention count and overall MB budget."""
    root = Path(artifacts_root).expanduser().resolve()
    if not root.is_dir():
        return {"ok": True, "removed": [], "freed_bytes": 0, "remaining_bytes": 0}

    active_set = {Path(p).expanduser().resolve() for p in active_paths if str(p or "").strip()}
    removed: list[str] = []
    freed_bytes = 0
    surviving: list[tuple[float, int, Path]] = []

    for svc_dir in sorted(root.iterdir()):
        if not svc_dir.is_dir():
            continue
        entries = [p for p in svc_dir.iterdir()]
        entries.sort(key=lambda p: (_entry_mtime(p), p.name), reverse=True)
        for idx, entry in enumerate(entries):
            resolved = entry.resolve()
            size = _entry_size(resolved)
            if idx >= max_per_service and resolved not in active_set:
                _remove_entry(resolved)
                removed.append(str(resolved))
                freed_bytes += size
            else:
                surviving.append((_entry_mtime(resolved), size, resolved))

    total_bytes = sum(sz for _, sz, _ in surviving)
    max_bytes = max(1, int(max_total_mb)) * 1024 * 1024
    if total_bytes > max_bytes:
        # Delete oldest non-active entries across all services until within budget
        surviving.sort(key=lambda item: item[0])
        for _, sz, resolved in surviving:
            if total_bytes <= max_bytes:
                break
            if resolved in active_set:
                continue
            _remove_entry(resolved)
            removed.append(str(resolved))
            freed_bytes += sz
            total_bytes = max(0, total_bytes - sz)

    return {
        "ok": True,
        "removed": removed,
        "freed_bytes": freed_bytes,
        "remaining_bytes": total_bytes,
    }
