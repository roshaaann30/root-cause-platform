# syntax=docker/dockerfile:1.7
# Platform image: API (default command) and worker (`python -m rcp.cli worker`).
# * runs as an unprivileged user (uid 10001); no capabilities are needed by either role
# * Python dependencies are installed from requirements/platform.txt with --require-hashes
# * the rootfs can be mounted read-only: writable state lives in /var/lib/rcp (volume) and tmpfs
# Base images: pin by digest in production (e.g. via Renovate); tags are used here because the build
# environment that produced this file could not reach a registry to resolve digests.

FROM node:22-bookworm-slim AS dashboard
WORKDIR /src/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

FROM python:3.12-slim-bookworm AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements/platform.txt /tmp/platform.txt
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --require-hashes --no-deps -r /tmp/platform.txt

FROM python:3.12-slim-bookworm AS runtime
# git: staging branches + patch application; util-linux: unshare/setpriv for the sandbox; tini: PID 1
# Exact Debian versions (hadolint DL3008), taken from the CI build log of 2026-12-12. When the base image
# moves to a newer point release and a version disappears from the mirror, the build fails loudly: update
# the pins from a fresh build log (`Setting up <pkg> (<version>)`).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git=1:2.39.5-0+deb12u3 util-linux=2.38.1-5+deb12u4 tini=0.19.0-1+b3 \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 rcp \
 && groupadd --system --gid 10003 rcpshare \
 && useradd --system --uid 10001 --gid rcp --groups rcpshare --home-dir /var/lib/rcp --shell /usr/sbin/nologin rcp \
 && mkdir -p /var/lib/rcp/data /var/lib/rcp/models /var/tmp/rcp-sandbox /telemetry /runtime \
 && chown -R rcp:rcp /var/lib/rcp /var/tmp/rcp-sandbox \
 && chown root:rcpshare /telemetry /runtime && chmod 2775 /telemetry /runtime
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
# /telemetry and /runtime are volumes shared with the shop services (uid 10002): owned by the shared
# group 10003, setgid, group-writable, identical in both images so a fresh volume gets the same
# ownership whichever container mounts it first.
# source is owned by root and not writable by the service user
COPY pyproject.toml README.md alembic.ini ./
COPY alembic alembic
COPY rcp rcp
COPY services services
COPY ml ml
COPY microservices microservices
COPY scripts scripts
COPY --from=dashboard /src/dashboard/dist dashboard/dist
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/var/lib/rcp \
    RCP_DATA_DIR=/var/lib/rcp/data \
    RCP_TARGET_REPO=/var/lib/rcp/data/target_repo \
    RCP_MODEL_DIR=/var/lib/rcp/models \
    RCP_SANDBOX_ROOT=/var/tmp/rcp-sandbox \
    RCP_SANDBOX_PYTHON=/opt/venv/bin/python \
    RCP_SANDBOX_BACKEND=namespace
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "services.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
HEALTHCHECK --interval=15s --timeout=5s --retries=5 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"]
