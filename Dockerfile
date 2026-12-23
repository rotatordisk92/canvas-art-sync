FROM python:3.13-slim
ARG APP_VERSION=dev
RUN apt-get update && apt-get install -y --no-install-recommends adb tzdata curl \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY canvas_art_sync ./canvas_art_sync
RUN useradd -u 1000 -m app && mkdir -p /data && chown app /data
USER app
ENV DATA_DIR=/data ADB_HOME=/data/adb PORT=8080 APP_VERSION=${APP_VERSION} PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fs http://127.0.0.1:${PORT}/healthz || exit 1
CMD ["python", "-m", "canvas_art_sync.app"]
