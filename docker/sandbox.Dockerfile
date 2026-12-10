# syntax=docker/dockerfile:1
# PatchPilot sandbox image: runs a repository's pytest suite with no network.
#
# The base image is pinned by digest (the multi-architecture index for
# python:3.12-slim observed on 2026-12-09), so it cannot change silently.
# Python packages are NOT downloaded here: scripts/build_images.sh downloads
# hash-pinned wheels on the host and builds with --network none, so nothing
# inside the build reaches the network.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN --mount=type=bind,source=wheels,target=/wheels \
    --mount=type=bind,source=sandbox-requirements.txt,target=/requirements.txt \
    pip install --no-cache-dir --no-index --no-deps --require-hashes \
        --find-links /wheels -r /requirements.txt

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

# Unprivileged "nobody" user; the test runner also passes --user explicitly.
USER 65534:65534
WORKDIR /workspace
