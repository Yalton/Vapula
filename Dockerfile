# Multi-stage Docker image for Vapula (controller + web UI, zero host sudo required).
# Stage 1: Build the React/Vite web UI.
FROM node:22-bookworm-slim AS ui-builder
WORKDIR /ui
COPY controller/vapula-ui/package.json controller/vapula-ui/package-lock.json ./
RUN npm ci
COPY controller/vapula-ui/ ./
RUN npm run build

# Stage 2: Runtime controller image.
FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data/home \
    PYTHONPATH=/app/controller

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git jq docker.io \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY controller/vapula-requirements.txt /app/controller/vapula-requirements.txt
RUN pip install --no-cache-dir -r /app/controller/vapula-requirements.txt

COPY controller/agent-fleet-scan.py controller/agent-fleet-watchdog.py controller/docker-entrypoint.sh /app/controller/
COPY controller/broker /app/controller/broker
COPY controller/catalog /app/controller/catalog
COPY controller/fleet /app/controller/fleet
COPY controller/vapula /app/controller/vapula
COPY controller/worker-image /app/controller/worker-image
COPY bin/vapula bin/vapula_config.py bin/vapula_bench.py /app/bin/
COPY --from=ui-builder /ui/dist /app/controller/vapula-ui/dist

RUN chmod +x /app/controller/docker-entrypoint.sh /app/bin/vapula \
    && mkdir -p /data/home/.config/vapula /data/home/.config/agent-fleet /data/home/.local/share/vapula /data/home/vapula/projects

EXPOSE 8800 8801
VOLUME ["/data"]
ENTRYPOINT ["/app/controller/docker-entrypoint.sh"]
