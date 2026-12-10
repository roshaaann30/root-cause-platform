# syntax=docker/dockerfile:1.7
# Image for the optional Docker sandbox backend: test dependencies of the target app only, no
# credentials. Runs with --network none --read-only --cap-drop ALL as uid 65534 (sandbox.py).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements/shopapp.txt /tmp/shopapp.txt
RUN pip install --require-hashes --no-deps -r /tmp/shopapp.txt && rm /tmp/shopapp.txt
USER 65534:65534
WORKDIR /work
