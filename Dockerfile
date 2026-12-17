FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --create-home appuser \
    && mkdir -p /app/data /app/backups \
    && chown -R appuser:appuser /app/data /app/backups

USER appuser

EXPOSE 8090

ENTRYPOINT ["python", "-m", "modem_manager"]
