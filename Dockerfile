# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Database configuration (non-secret). The application builds its connection
# string from these at startup. DB_PASSWORD is deliberately NOT set here:
# supply it at runtime (docker run -e, an orchestrator secret, or a compose .env file).
ENV DB_HOST=db \
    DB_PORT=5432 \
    DB_NAME=trades \
    DB_USER=trades

WORKDIR /app

# Apply available OS security updates and create an unprivileged runtime user
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py schemas.py trade_store.py api.py expiry_job.py ./

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

# One worker per container. Scale by running more containers; the database
# enforces consistency across them.
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
