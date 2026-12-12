#!/usr/bin/env bash
set -euo pipefail

# Bootstrap a clean Docker worker host for LaneBox swimlane workloads.

LANEBOX_HOME="${LANEBOX_HOME:-/opt/lanebox}"
MIN_PYTHON_MINOR=11

log() {
  printf '[lanebox-bootstrap] %s\n' "$*"
}

check_cmd() {
  local cmd="$1"
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required command: $cmd" >&2
    return 1
  fi
}

main() {
  log "Checking host toolchain..."
  check_cmd docker
  check_cmd git
  check_cmd python3

  local py_ver
  py_ver="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
  local py_major="${py_ver%%.*}"
  local py_minor="${py_ver#*.}"
  if [ "$py_major" -lt 3 ] || [ "$py_minor" -lt "$MIN_PYTHON_MINOR" ]; then
    echo "Python 3.${MIN_PYTHON_MINOR}+ required (found $py_ver)" >&2
    exit 1
  fi

  if ! docker info >/dev/null 2>&1; then
    echo "Docker daemon is not reachable by current user" >&2
    exit 1
  fi

  log "Preparing workspace directories under $LANEBOX_HOME..."
  mkdir -p "$LANEBOX_HOME"/{repos,worktrees,artifacts,logs,data,tls}

  if command -v mvn >/dev/null 2>&1; then
    log "Maven detected: $(mvn -version | head -n 1)"
  else
    log "Note: mvn not found locally (only needed if building Maven services directly on this node)."
  fi

  if command -v pnpm >/dev/null 2>&1; then
    log "pnpm detected: $(pnpm --version)"
  else
    log "Note: pnpm not found locally (only needed if building Node frontends directly on this node)."
  fi

  log "Worker bootstrap checks passed (home=$LANEBOX_HOME, python=$py_ver)."
}

main "$@"
