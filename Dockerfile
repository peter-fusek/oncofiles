# Production image for oncofiles.
#
# Built by GitHub Actions (.github/workflows/ci.yml, job `build`) for
# linux/arm64 and pushed to ghcr.io/peter-fusek/oncofiles:<sha>. The Mac mini
# VM only pulls it (deploy/Dockerfile.coolify) — no compiling and no GitHub
# release downloads on the production host (Railpack's `mise install` fetched
# Python and uv anonymously from GitHub releases; a GitHub incident on
# 2026-11-08 made every deploy fail).
#
# Network needed at build time: Docker Hub (base image), Debian mirrors
# (runtime stage: curl), PyPI (uv + locked dependencies, plus setuptools to
# build dkimpy's sdist).
# Nothing is fetched at container start. No build-time secrets (#550).

# Pinned by digest (#1618): the tag alone can move under us between two builds.
# The digest is the multi-arch index of python:3.12-slim-trixie on 2026-12-23.
# Bump tag and digest together (Dependabot `docker`, or by hand:
# `docker buildx imagetools inspect python:3.12-slim-trixie`); a stale pin
# means missed Debian and CPython security updates, so do not let it age.
ARG PYTHON_IMAGE=python:3.12-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

# ── build stage: compile the locked environment ──────────────────────────
FROM ${PYTHON_IMAGE} AS build

# No compiler toolchain on purpose. Every locked package has a linux/aarch64
# cp312 / abi3 or pure-Python wheel except dkimpy, which publishes only an
# sdist; it is pure Python (setup.py, no extension modules), so uv builds it
# with setuptools and no compiler. `--no-build` is therefore not usable, but
# with no C compiler, cmake or Rust in this image a package that would need a
# native source build fails the image build loudly instead of compiling.
# (The Rust/CMake toolchain was for libsql, removed with Turso in #617.)

# uv from PyPI (pinned), not from GitHub releases.
RUN pip install --no-cache-dir uv==0.13.5

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12

WORKDIR /app

# Dependencies first: this layer (download + install of the locked wheels)
# is reused until pyproject.toml / uv.lock change.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-install-project

# Editable install of the project itself: the code resolves paths from the
# source tree (config.BASE_DIR = /app → data/, migrations/, assets/landing/),
# so the venv points at /app/src via a .pth file.
COPY src ./src
RUN uv sync --locked

# ── runtime stage ─────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE}

# Links the GHCR package to the repository.
LABEL org.opencontainers.image.source="https://github.com/peter-fusek/oncofiles" \
      org.opencontainers.image.licenses="MIT"

# Commit of this image, shown on /health (#610). Public repo: not sensitive.
ARG GIT_SHA=""
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    ONCOFILES_GIT_SHA=$GIT_SHA

# curl: Coolify runs its health check (GET /health) inside the container.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY migrations ./migrations
COPY assets ./assets
# Non-root runtime user with a FIXED uid/gid (macmini#3, 3.1). The Coolify
# volume mounted at /app/data must be owned by 10001:10001 — chown it once
# before the first deploy of this image (the app only writes /app/data and
# /tmp). HOME=/tmp so no library writes into a root-owned directory.
RUN groupadd --system --gid 10001 oncofiles \
    && useradd --system --uid 10001 --gid 10001 --home-dir /tmp --no-create-home \
        --shell /usr/sbin/nologin oncofiles \
    && mkdir -p /app/data \
    && chown 10001:10001 /app/data
ENV HOME=/tmp
USER 10001:10001

EXPOSE 8080

# Installed entry point, not `uv run`: no re-sync, no network at start.
CMD ["oncofiles-mcp"]
