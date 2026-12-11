"""Prometheus metrics shared by the API modules."""

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter("rcp_api_requests_total", "API requests", ["route", "status"])
HTTP_LATENCY = Histogram("rcp_api_request_seconds", "API latency", ["route"])
INVESTIGATIONS = Counter("rcp_investigations_total", "Investigations requested", ["status"])
JOBS = Gauge("rcp_jobs", "Jobs in the durable queue by status", ["status"])
PARTITION_BYTES = Gauge("rcp_partition_bytes", "Size of each telemetry partition", ["table", "partition"])
PARTITION_ROWS = Gauge(
    "rcp_partition_rows_estimate", "Estimated rows per telemetry partition", ["table", "partition"]
)
