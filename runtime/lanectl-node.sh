#!/usr/bin/env bash
set -euo pipefail

# Clean-Room node runtime helper for LaneBox containers.
CONTAINER_PREFIX="${LANEBOX_CONTAINER_PREFIX:-lanebox}"

validate_ident() {
  local val="$1"
  local label="$2"
  if [[ ! "$val" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$ ]]; then
    echo "Invalid ${label}: ${val}" >&2
    exit 2
  fi
}

container_name() {
  local svc="$1"
  local tag="$2"
  printf '%s-%s-%s\n' "$CONTAINER_PREFIX" "$svc" "$tag"
}

cmd_status() {
  local svc="$1"
  local tag="$2"
  validate_ident "$svc" "service"
  validate_ident "$tag" "tag"
  local cname
  cname="$(container_name "$svc" "$tag")"
  docker inspect --format '{{.Name}} {{.State.Status}}' "$cname" 2>/dev/null || echo "${cname} missing"
}

cmd_sleep() {
  local svc="$1"
  local tag="$2"
  validate_ident "$svc" "service"
  validate_ident "$tag" "tag"
  local cname
  cname="$(container_name "$svc" "$tag")"
  docker update --restart=no "$cname" >/dev/null 2>&1 || true
  docker stop -t 10 "$cname" >/dev/null
  echo "Slept ${cname}"
}

cmd_wake() {
  local svc="$1"
  local tag="$2"
  validate_ident "$svc" "service"
  validate_ident "$tag" "tag"
  local cname
  cname="$(container_name "$svc" "$tag")"
  docker start "$cname" >/dev/null
  docker update --restart=unless-stopped "$cname" >/dev/null 2>&1 || true
  echo "Woke ${cname}"
}

usage() {
  echo "Usage: $0 {status|sleep|wake} <service> <tag>" >&2
  exit 2
}

main() {
  local action="${1:-}"
  local svc="${2:-}"
  local tag="${3:-}"
  [ -n "$action" ] && [ -n "$svc" ] && [ -n "$tag" ] || usage
  case "$action" in
    status) cmd_status "$svc" "$tag" ;;
    sleep) cmd_sleep "$svc" "$tag" ;;
    wake) cmd_wake "$svc" "$tag" ;;
    *) usage ;;
  esac
}

main "$@"
