# Platform API + dashboard + agent worker.
FROM node:22-slim AS dashboard
WORKDIR /app/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci
COPY dashboard/ ./
RUN npm run build

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git util-linux && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY rcp rcp
COPY services services
COPY ml ml
COPY microservices microservices
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch \
 && pip install --no-cache-dir -e ".[ml]"
COPY alembic alembic
COPY alembic.ini ./
COPY scripts scripts
COPY --from=dashboard /app/dashboard/dist dashboard/dist
ENV RCP_DATABASE_URL=postgresql+psycopg://rcp:rcp@postgres:5432/rcp
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn services.api.main:app --host 0.0.0.0 --port 8000"]
