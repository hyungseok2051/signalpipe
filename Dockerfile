# SignalPipe - official-API buying intent signals
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SIGNALPIPE_ENV=production \
    SIGNALPIPE_DATABASE_URL=sqlite:////tmp/signalpipe.db \
    SIGNALPIPE_AUTO_INGEST=1 \
    SIGNALPIPE_AUTO_INGEST_DAYS=7 \
    SIGNALPIPE_COLLECTOR=1 \
    SIGNALPIPE_COLLECTOR_INTERVAL_MINUTES=60

WORKDIR /app

RUN adduser --disabled-password --gecos "" appuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run_signals.py ./

RUN mkdir -p /app/data /app/exports && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
