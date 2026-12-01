FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOC_EXTRACTOR_HOME=/data \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_PATH=/mcp

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md requirements.txt LICENSE ./
COPY ai_features.py extractors.py processing.py server.py store.py ./

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir ".[tokens]" \
    && useradd --create-home --shell /bin/sh appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data /app

USER appuser
VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["document-context-mcp"]
