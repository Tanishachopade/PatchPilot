#!/usr/bin/env bash
# Check that a Docker daemon is reachable; optionally start one.
#
# Usage: scripts/ensure_docker.sh [--start-daemon]
#
# Default: only checks. If Docker is unreachable, prints guidance and exits 1.
# --start-daemon: ONLY on Linux, ONLY as root, ONLY when `dockerd` is installed
#   but not running (e.g. an ephemeral cloud container), starts `dockerd` in the
#   background and waits for it. It never changes daemon configuration.
set -euo pipefail

START_DAEMON=0
for arg in "$@"; do
  case "$arg" in
    --start-daemon) START_DAEMON=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker CLI not found. Install Docker Engine (Linux) or Docker Desktop (macOS/Windows)." >&2
  exit 1
fi

if docker info >/dev/null 2>&1; then
  echo "Docker is available (server $(docker info --format '{{.ServerVersion}}'))."
  exit 0
fi

if [[ "$START_DAEMON" -ne 1 ]]; then
  echo "Docker daemon is not reachable. Start Docker (e.g. Docker Desktop, or" >&2
  echo "'sudo systemctl start docker'), or rerun with --start-daemon on Linux as root." >&2
  exit 1
fi

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "--start-daemon is only supported on Linux; start Docker Desktop instead." >&2
  exit 1
fi
if [[ "$(id -u)" -ne 0 ]]; then
  echo "--start-daemon requires root; use your system's service manager instead." >&2
  exit 1
fi
if ! command -v dockerd >/dev/null 2>&1; then
  echo "dockerd is not installed; cannot start a daemon." >&2
  exit 1
fi
if pgrep -x dockerd >/dev/null 2>&1; then
  echo "dockerd is running but not reachable; refusing to start a second daemon." >&2
  exit 1
fi

LOG_FILE="${TMPDIR:-/tmp}/patchpilot-dockerd.log"
echo "Starting dockerd (log: $LOG_FILE) ..."
nohup dockerd >"$LOG_FILE" 2>&1 &
for _ in $(seq 1 30); do
  if docker info >/dev/null 2>&1; then
    echo "Docker is available (server $(docker info --format '{{.ServerVersion}}'))."
    exit 0
  fi
  sleep 1
done
echo "dockerd did not become ready within 30s; see $LOG_FILE" >&2
exit 1
