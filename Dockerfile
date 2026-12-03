FROM node:24-bookworm-slim AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:57d96f71de145a98e7ceca18ee4ade77bba4103a33a72dfaea026b23625c6bf0 AS vaapi
COPY tools/build_vaapi.sh /tmp/build_vaapi.sh
COPY tools/vaapi/ /tmp/vaapi-cache/
RUN mkdir /runtime && \
    if [ -f /tmp/vaapi-cache/runtime.tar ]; then \
      cd /tmp/vaapi-cache && sha256sum -c SHA256SUMS && tar -xf runtime.tar -C /runtime; \
    else \
      sh /tmp/build_vaapi.sh /tmp/vaapi-build /tmp/vaapi-cache/libva-2.22.0.tar.gz && \
      tar -xf /tmp/vaapi-build/runtime.tar -C /runtime; \
    fi

FROM python:3.12-slim-bookworm@sha256:57d96f71de145a98e7ceca18ee4ade77bba4103a33a72dfaea026b23625c6bf0
COPY --from=vaapi /runtime/ /
WORKDIR /app
ARG CLOUDRIFT_VERSION=1.4.10
LABEL org.opencontainers.image.title="Cloudrift" \
    org.opencontainers.image.source="https://github.com/aevyrian/Cloudrift" \
    org.opencontainers.image.licenses="GPL-3.0" \
    org.opencontainers.image.version="$CLOUDRIFT_VERSION"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/python \
    APP_DATA=/data APP_MEDIA=/media APP_CORE=/app/vendor/TikTokDownloader
COPY requirements.txt ./
COPY tools/debian_ffmpeg.py /tmp/debian_ffmpeg.py
COPY tools/ffmpeg/debian-lock.json /tmp/cloudrift-ffmpeg/debian-lock.json
RUN set -eu; \
    export LC_ALL=C; \
    work=/tmp/cloudrift-ffmpeg; \
    lock="$work/debian-lock.json"; \
    test "$(dpkg --print-architecture)" = amd64; \
    python /tmp/debian_ffmpeg.py --lock "$lock" fetch-runtime "$work"; \
    python /tmp/debian_ffmpeg.py --lock "$lock" apt-sources "$work/sources.list"; \
    mkdir -p "$work/lists/partial"; \
    install_deps() { apt-get -o "Dir::Etc::sourcelist=$work/sources.list" \
        -o Dir::Etc::sourceparts=- -o "Dir::State::lists=$work/lists" -o Acquire::Retries=3 "$@"; }; \
    install_deps update; \
    install_deps install -y --no-install-recommends "$work"/*.deb; \
    ffmpeg -hide_banner -encoders > "$work/encoders"; \
    for codec in libx264 aac h264_vaapi h264_qsv; do \
        grep -Eq "[[:space:]]${codec}([[:space:]]|$)" "$work/encoders"; \
    done; \
    ffmpeg -nostdin -v error -f lavfi -i color=size=64x64:rate=5 -f lavfi -i sine=frequency=1000 \
        -t 1 -c:v libx264 -pix_fmt yuv420p -c:a aac -movflags +frag_keyframe+empty_moov "$work/smoke.mp4"; \
    ffprobe -v error -show_entries stream=codec_name -of csv=p=0 "$work/smoke.mp4" > "$work/codecs"; \
    grep -Fx h264 "$work/codecs"; grep -Fx aac "$work/codecs"; \
    mkdir -p /usr/share/doc/cloudrift-ffmpeg; \
    cp "$lock" /usr/share/doc/cloudrift-ffmpeg/debian-lock.json; \
    dpkg-query -W > /usr/share/doc/cloudrift-ffmpeg/runtime-packages.txt; \
    rm -rf "$work" /tmp/debian_ffmpeg.py
COPY vendor/TikTokDownloader/requirements.txt vendor/TikTokDownloader/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=tools/wheels,target=/wheels \
    if [ -f /wheels/requirements.sha256 ]; then \
      sha256sum -c /wheels/requirements.sha256 && \
      pip install --no-index --find-links=/wheels --require-hashes --target=/opt/python -r /wheels/requirements.txt; \
    else \
      pip install --only-binary=:all: --timeout=120 --retries=5 --target=/opt/python -r requirements.txt; \
    fi
COPY app ./app
COPY --from=frontend /frontend/dist ./frontend/dist
COPY LICENSE THIRD_PARTY_NOTICES.md ./
COPY licenses/ ./licenses/
COPY vendor/TikTokDownloader ./vendor/TikTokDownloader
COPY userscripts ./userscripts
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/livez', timeout=5)"]
CMD ["python", "-m", "app"]
