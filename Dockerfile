# Pinned by digest so a rebuild gets the same base; Dependabot (.github/dependabot.yml)
# opens a PR when the 3.11-slim image is updated.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

ARG INSTALL_TRAFILATURA=0
ARG INSTALL_FFMPEG=0

WORKDIR /app

# The server runs as this unprivileged user (see docker-entrypoint.sh)
RUN useradd --system --no-create-home --uid 10001 --user-group marrow

# Optional extras: trafilatura (article extraction tier) and ffmpeg (ASR chunking)
RUN if [ "$INSTALL_FFMPEG" = "1" ]; then \
        apt-get update \
        && apt-get install -y --no-install-recommends ffmpeg \
        && rm -rf /var/lib/apt/lists/*; \
    fi \
    && if [ "$INSTALL_TRAFILATURA" = "1" ]; then \
        pip install --no-cache-dir 'trafilatura==2.4.0'; \
    fi

# Front-end (served from /app) and server + fetcher scripts
COPY index.html settings.html login.html favicon.ico favicon.svg apple-touch-icon.png manifest.webmanifest sw.js ./
COPY fonts/ ./fonts/
COPY news_server.py news_fetch.py diversions.py config.py storage.py security.py auth.py \
     backup.py observability.py login_throttle.py feed_discover.py feed_cache.py reading_rules.py reader_notes.py extractor.py asr_client.py podcast_ingest.py backlog_worker.py weather.py \
     settings_io.py search_index.py text_utils.py ./
COPY assets/ ./assets/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# NEWS_DIR holds accounts, per-user editions, sidecars and the backlog queue
# (usually a volume in docker-compose), so rebuilding the image preserves data.
ENV NEWS_DIR=/data \
    PORT=8080 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN mkdir -p /data && chown marrow:marrow /data

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python3 -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8080'), timeout=4)" || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python3", "news_server.py"]
