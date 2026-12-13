# PeakCut: one image with the web server, the clip pipeline and ffmpeg.
FROM python:3.11-slim

ARG PEAKCUT_INTEL_QSV=0
RUN set -eu; \
    if [ "$PEAKCUT_INTEL_QSV" = "1" ]; then \
        sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates bzip2 fonts-noto-core fonts-noto-cjk fonts-noto-color-emoji; \
    if [ "$PEAKCUT_INTEL_QSV" = "1" ]; then \
        apt-get install -y --no-install-recommends intel-media-va-driver-non-free libmfx-gen1.2; \
    fi; \
    rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY studio studio
COPY web web

ENV PEAKCUT_DATA=/data \
    PEAKCUT_HOST=0.0.0.0 \
    PEAKCUT_PORT=8765 \
    PEAKCUT_TRUST_PROXY=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4)"
# the first start downloads the speech model into /data/models by itself (about 480 MB)
CMD ["python", "-m", "studio.server"]
