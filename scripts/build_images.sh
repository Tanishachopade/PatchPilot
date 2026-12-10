#!/usr/bin/env bash
# Build PatchPilot's sandbox image.
#
# Usage: scripts/build_images.sh
#
# Steps:
#   1. Download the hash-pinned wheels in docker/sandbox-requirements.txt on the
#      HOST (pip verifies every SHA-256).
#   2. Build the image with --network none: the build installs only those local
#      wheels, so nothing inside the build can reach the network.
# The base image itself is pulled by the Docker daemon (pinned by digest).
# Requires: docker, python3 with pip.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE_TAG="patchpilot-sandbox:py3.12"
DOCKER_DIR="$ROOT_DIR/docker"

"$ROOT_DIR/scripts/ensure_docker.sh"

CONTEXT_DIR="$(mktemp -d)"
trap 'rm -rf "$CONTEXT_DIR"' EXIT
cp "$DOCKER_DIR/sandbox.Dockerfile" "$DOCKER_DIR/sandbox-requirements.txt" "$CONTEXT_DIR/"

echo "Downloading hash-pinned wheels on the host ..."
python3 -m pip download --quiet --disable-pip-version-check \
  --only-binary=:all: --no-deps --require-hashes \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp \
  --dest "$CONTEXT_DIR/wheels" -r "$CONTEXT_DIR/sandbox-requirements.txt"

# The daemon pulls the base image from Docker Hub, which rate-limits anonymous
# pulls (HTTP 429 was observed in Phase 0): retry with increasing waits.
attempt=1
max_attempts=4
until docker build --network none --tag "$IMAGE_TAG" \
    --file "$CONTEXT_DIR/sandbox.Dockerfile" "$CONTEXT_DIR"; do
  if [[ "$attempt" -ge "$max_attempts" ]]; then
    echo "Image build failed after $attempt attempts." >&2
    exit 1
  fi
  wait_s=$((attempt * 15))
  echo "Build attempt $attempt failed; retrying in ${wait_s}s ..." >&2
  sleep "$wait_s"
  attempt=$((attempt + 1))
done
echo "Built $IMAGE_TAG"
