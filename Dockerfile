# Spice Villa's Kitchen — Smart Restaurant OS (full version)
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    SPICE_DB=/data/spice_villa.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py generate_icons.py reset_owner.py backup.sh run.sh ./
COPY static ./static
RUN python generate_icons.py \
    && mkdir -p /data \
    && useradd --create-home appuser \
    && chown -R appuser:appuser /app /data

USER appuser
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/api/health', timeout=4)"

CMD ["python", "app.py"]
