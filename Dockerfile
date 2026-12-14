# RTMP Multiview (developed with AI) - web multiviewer / ingest server in a container.
#   docker build -t rtmp-multiview .
#   docker run -d -p 8585:8585 -e MV_PASSWORD=... -v ./config:/config rtmp-multiview

# --- OMT (Open Media Transport, MIT licence): libvmx codec + libomt, built from source -------
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS omt
RUN apt-get update \
 && apt-get install -y --no-install-recommends clang zlib1g-dev git ca-certificates python3 \
 && rm -rf /var/lib/apt/lists/*
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
WORKDIR /src
RUN for r in libomtnet libomt libvmx; do \
      git clone --depth 1 "https://github.com/openmediatransport/$r.git" "$r" || exit 1; \
      echo "$r $(git -C $r rev-parse --short HEAD)"; \
    done
RUN cd /src/libvmx/build && bash ./buildlinuxx64.sh
# mDNS discovery is optional: without a reachable avahi-daemon OMT still works by address
COPY tools/patch_libomtnet.py /src/
RUN python3 /src/patch_libomtnet.py /src/libomtnet
# libomt links the prebuilt ../libomtnet/bin/Release/netstandard2.0/libomtnet.dll
RUN cd /src/libomtnet && dotnet build libomtnet.sln -c Release \
 && test -s /src/libomtnet/bin/Release/netstandard2.0/libomtnet.dll
RUN cd /src/libomt/build && bash ./buildlinuxx64.sh
RUN mkdir -p /out \
 && cp "$(find /src/libvmx -name libvmx.so | head -1)" /out/ \
 && cp "$(find /src/libomt -path '*native*' -name libomt.so | head -1)" /out/ \
 && (cp /src/libomt/LICENSE* /out/ 2>/dev/null || true) \
 && ls -l /out && test -s /out/libomt.so && test -s /out/libvmx.so

# --- runtime -------------------------------------------------------------------------------
FROM debian:trixie-slim

LABEL org.opencontainers.image.source="https://github.com/RedMoreBlue/rtmp-multiview" \
      org.opencontainers.image.title="RTMP Multiview (developed with AI)" \
      org.opencontainers.image.description="2x2 multiviewer and ingest server for RTMP/HLS/SRT feeds with tallies, audio meters and clock, viewed live in the browser, with optional OMT/NDI outputs"

RUN apt-get update \
 && icu=$(apt-cache search --names-only '^libicu[0-9]+$' | awk '{print $1}' | sort -V | tail -1) \
 && apt-get install -y --no-install-recommends \
      python3 python3-numpy python3-pil ffmpeg fonts-dejavu-core ca-certificates tzdata libavahi-client3 $icu \
 && rm -rf /var/lib/apt/lists/*

# OMT libraries (used only when an OMT output is switched on; needs a CPU with AVX2)
COPY --from=omt /out/ /usr/local/lib/
RUN ldconfig

# unprivileged user; /config holds config.json (stream keys) and must be writable by uid 10001
RUN useradd --system --uid 10001 --home-dir /config --shell /usr/sbin/nologin multiview \
 && mkdir -p /config /app && chown multiview:multiview /config

COPY multiview.py /app/multiview.py

# NDI is not included (its licence doesn't allow that here). For NDI outputs mount the NDI
# runtime (libndi.so.6) into /opt/ndi, see README "Ingest outputs".
ENV MV_CONFIG=/config/config.json \
    MV_PORT=8585 \
    MV_REQUIRE_PASSWORD=1 \
    NDI_RUNTIME_DIR_V6=/opt/ndi \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER multiview
WORKDIR /config
VOLUME /config
EXPOSE 8585

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('MV_PORT', '8585'), timeout=4)"]

ENTRYPOINT ["python3", "/app/multiview.py"]
CMD ["--headless"]
