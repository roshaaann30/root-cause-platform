# syntax=docker/dockerfile:1.7
# One image for all five shopapp services; SERVICE selects which one runs.
FROM python:3.12-slim-bookworm
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements/shopapp.txt /tmp/shopapp.txt
RUN pip install --require-hashes --no-deps -r /tmp/shopapp.txt && rm /tmp/shopapp.txt \
 && groupadd --system --gid 10002 shop && groupadd --system --gid 10003 rcpshare \
 && useradd --system --uid 10002 --gid shop --groups rcpshare --no-create-home shop \
 && mkdir -p /telemetry /runtime && chown root:rcpshare /telemetry /runtime && chmod 2775 /telemetry /runtime
WORKDIR /srv
COPY microservices/shopapp shopapp
COPY microservices/config config
ENV SHOPAPP_TELEMETRY_DIR=/telemetry SHOPAPP_FAULT_CONFIG=/runtime/faults.json SHOPAPP_STATE_DIR=/tmp/state
USER 10002:10002
CMD ["sh", "-c", "exec uvicorn shopapp.${SERVICE}.app:app --host 0.0.0.0 --port ${PORT}"]
