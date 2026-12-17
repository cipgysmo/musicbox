FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ffmpeg: audio extraction + tag/thumbnail embedding
# deno + yt-dlp-ejs: YouTube's current JS challenges cannot be solved without a JS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        deno \
        curl \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY musicbox /app/musicbox
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV MUSICBOX_HOST=0.0.0.0 \
    MUSICBOX_PORT=8756 \
    MUSICBOX_DATA=/data/state \
    MUSICBOX_LIBRARY=/data/music

EXPOSE 8756

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${MUSICBOX_PORT}/api/health" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
