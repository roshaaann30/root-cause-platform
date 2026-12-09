# Image for the Docker sandbox backend: test dependencies only, no credentials, run as nobody
# with --network none --read-only --cap-drop ALL (see services/verification/sandbox.py).
FROM python:3.12-slim
RUN pip install --no-cache-dir pytest anyio fastapi httpx psutil prometheus-client opentelemetry-sdk \
    opentelemetry-exporter-otlp-proto-http "uvicorn[standard]"
USER 65534:65534
WORKDIR /work
