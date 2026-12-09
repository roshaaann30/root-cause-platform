# One image for all five shopapp services; SERVICE selects which one runs.
FROM python:3.12-slim
WORKDIR /srv
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" httpx psutil prometheus-client \
    opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
COPY microservices/shopapp shopapp
COPY microservices/config config
ENV SHOPAPP_TELEMETRY_DIR=/telemetry SHOPAPP_FAULT_CONFIG=/runtime/faults.json SHOPAPP_STATE_DIR=/tmp/state
CMD ["sh", "-c", "uvicorn shopapp.${SERVICE}.app:app --host 0.0.0.0 --port ${PORT}"]
