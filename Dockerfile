# nrk-lib: web UI around yt-dlp for downloading NRK TV series and films
# into a media library. Ready-made images: ghcr.io/erikkgarcia/nrk-lib
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

# Empty = newest yt-dlp at build time. The published image is rebuilt every week,
# so it picks up yt-dlp fixes when NRK changes something.
ARG YTDLP_VERSION=
RUN pip install --no-cache-dir --root-user-action=ignore \
      "yt-dlp${YTDLP_VERSION:+==$YTDLP_VERSION}" mutagen \
 && yt-dlp --version > /etc/yt-dlp-version

# Runs as an ordinary user (uid 1000), never as root. Change with `user:` in compose.
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin nrklib \
 && mkdir -p /config && chown 1000:1000 /config

WORKDIR /app
COPY app.py index.html icon.svg apple-touch-icon.png /app/

# Set by the GitHub build (e.g. 1.2.0); shown at the bottom of the page.
ARG VERSION=dev
ENV PYTHONUNBUFFERED=1 PORT=8097 CONFIG_DIR=/config NRKLIB_VERSION=$VERSION
USER 1000:1000
EXPOSE 8097
VOLUME /config
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://localhost:%s/api/health' % os.environ.get('PORT','8097'),timeout=4)"
CMD ["python", "/app/app.py"]
