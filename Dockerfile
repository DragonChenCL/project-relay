FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    RELAY_DB=/app/data/relay.db \
    RELAY_ADMIN_FILE=/app/data/admin-key

WORKDIR /app

COPY requirements.lock ./
RUN python -m pip install --no-cache-dir -r requirements.lock

COPY relay.py relay_schema.py ./
COPY scripts/prepare_data.py ./prepare_data.py
COPY web/ ./web/

# The deployment runs with the host user's UID/GID. Source files must remain
# readable even if their checkout permissions were originally owner-only.
RUN mkdir -p /app/data && chmod -R a=rX /app

USER 10001:10001
EXPOSE 18457

HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=6 \
  CMD python -c "import os,urllib.request; r=urllib.request.Request('http://127.0.0.1:18457/healthz',headers={'Host':os.environ['RELAY_HOST']}); o=urllib.request.build_opener(urllib.request.ProxyHandler({})); o.open(r,timeout=3).close()"

CMD ["python", "-m", "uvicorn", "relay:app", "--host", "0.0.0.0", "--port", "18457", "--workers", "1", "--no-access-log"]
