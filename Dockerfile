FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# deno is not packaged in Debian, so take the upstream release binary.
# It is required: YouTube's current JS challenges need a JavaScript runtime.
ARG DENO_VERSION=v2.9.9

# ffmpeg: audio extraction + tag/thumbnail embedding
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        curl \
        unzip \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

ARG TARGETARCH
RUN case "${TARGETARCH}" in \
        amd64) DENO_ARCH="x86_64" ;; \
        arm64) DENO_ARCH="aarch64" ;; \
        *) echo "unsupported architecture: ${TARGETARCH}" && exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/deno.zip \
        "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-${DENO_VERSION}-linux-${DENO_ARCH}.zip" \
    && unzip -o /tmp/deno.zip -d /usr/local/bin \
    && chmod +x /usr/local/bin/deno \
    && rm /tmp/deno.zip \
    && deno --version | head -1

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
