FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates nodejs npm \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY tools.py http_mcp.py ./

ENV WORKSPACE_CONTAINER=1 WORKSPACE_HOST=0.0.0.0 WORKSPACE_ROOT=/data WORKSPACE_HTTP_PORT=7341 PYTHONUNBUFFERED=1

RUN mkdir -p /data
VOLUME /data
EXPOSE 7341

CMD ["python3", "http_mcp.py"]
