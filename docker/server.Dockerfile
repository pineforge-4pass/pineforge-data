# syntax=docker/dockerfile:1@sha256:87999aa3d42bdc6bea60565083ee17e86d1f3339802f543c0d03998580f9cb89

ARG PINEFORGE_RELEASE_IMAGE=ghcr.io/pineforge-4pass/pineforge-release:2.0.2@sha256:5d49216af2e32dbb990130c98359c11ec1f6a927fd9230bb56fe7108ffd88778

# The server's libraries hold compiled code for one Python version, and the
# release image chooses it: ask that image, and install for what it says.
FROM ${PINEFORGE_RELEASE_IMAGE} AS release-python
RUN python3 -c "import sys; open('/tmp/python-version', 'w').write('%d.%d' % sys.version_info[:2])"

FROM python:3.11-slim-bookworm@sha256:f5cf0344c9886ff24d34797578d5d7dd6e8911ae0fe5962bb55d0f89603ec361 AS server-builder
COPY --from=release-python /tmp/python-version /tmp/python-version
RUN python -m pip install --no-cache-dir --target /opt/pineforge-server-deps \
    --only-binary=:all: --python-version "$(cat /tmp/python-version)" \
    'fastapi>=0.139,<0.140' \
    'uvicorn>=0.51,<0.52'

FROM ${PINEFORGE_RELEASE_IMAGE}
ARG PINEFORGE_RELEASE_IMAGE
ARG PINEFORGE_HUB_COMMIT=3b31fd2d158a39baacefe9818312b93e8cc80d13

USER root
COPY --from=server-builder /opt/pineforge-server-deps /opt/pineforge-server-deps
COPY src/pineforge_data /opt/pineforge-server/pineforge_data
RUN mkdir -p /cache \
    && chown 10001:10001 /cache

ENV PYTHONPATH=/opt/pineforge-server:/opt/pineforge-server-deps:/opt/pineforge/pycodegen \
    PINEFORGE_RELEASE_IMAGE=${PINEFORGE_RELEASE_IMAGE} \
    PINEFORGE_HUB_COMMIT=${PINEFORGE_HUB_COMMIT} \
    PINEFORGE_RELEASE_ENTRYPOINT=/opt/pineforge/bin/entrypoint.sh \
    PINEFORGE_RELEASE_RUN_JSON=/opt/pineforge/bin/run_json.py \
    PINEFORGE_SERVER_CACHE_DIR=/cache \
    PINEFORGE_SERVER_CONCURRENCY=2 \
    PINEFORGE_SERVER_MAX_QUEUE=8 \
    PINEFORGE_SERVER_QUEUE_TIMEOUT=30 \
    PINEFORGE_SERVER_EXECUTION_TIMEOUT=300 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="pineforge-data-backtest-server" \
      org.opencontainers.image.description="Concurrent FastAPI service backed by pineforge-release" \
      org.opencontainers.image.source="https://github.com/pineforge-4pass/pineforge-data" \
      org.opencontainers.image.licenses="Apache-2.0"

# /var/tmp: the engine's disk folder, also writable under --read-only.
VOLUME ["/cache", "/var/tmp"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2).read()"]

USER 10001
# A library built for another Python than the image's fails here, with the reason.
RUN ["python3", "-c", "import fastapi, uvicorn, pineforge_data.server"]
ENTRYPOINT ["python3", "-m", "uvicorn"]
CMD ["pineforge_data.server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
