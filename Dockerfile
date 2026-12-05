# Publishing QA Hub — standalone deployment image.
#
# Python serves the hub; Node is present because the zero-setup checklist
# export (/api/checklist.*) reuses the REAL Apps Script logic by running
# apps_script/QA_Sheet_Sync.gs through render_checklist.js + sheet_mock.js.
# One source of truth: what you download is exactly what a sheet sync writes.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=7878

RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && node --version

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Put writable data (SQLite history, sync_config.json) outside the source tree
# so it survives redeploys when a persistent disk is mounted at /data.
RUN mkdir -p /data /tmp/qa_hub_data

EXPOSE 7878

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','7878')+'/health',timeout=4)"

# Long timeout: a batch of article URLs can legitimately take a few minutes.
# exec ensures Gunicorn receives SIGTERM directly; 1 worker x 8 threads fits 512MB RAM cleanly.
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-7878} --workers 1 --threads 8 --timeout 300 --access-logfile - --error-logfile - app:app"]
