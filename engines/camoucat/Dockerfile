# Camoucat render sidecar. Build from the repository root:
#   docker build -f engines/camoucat/Dockerfile -t camoucat-sidecar .
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7

ENV CAMOUCAT_TELEMETRY=0 \
    DO_NOT_TRACK=1 \
    XDG_CACHE_HOME=/opt/cache \
    HOME=/tmp \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# Firefox runtime libraries plus Xvfb (headless="virtual", so WebGL exists).
# Digest-pinned Debian base; apt versions float with distro security updates.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libasound2 \
        libdbus-glib-1-2 \
        libgtk-3-0 \
        libx11-xcb1 \
        tini \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY engines/camoucat/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.txt

# Browser and fpgen model are baked at build time into a fixed cache. The install
# directory suffix is the first 8 hex chars of the release zip sha256, which camoucat
# checks on download; assert it equals the pin for this architecture.
#   x86_64 712e6b1c7485e040ac12b37444730c59623b79276260b99bb7c77295ac6d170b
#   arm64  c3e1fb4aa9106180140fdda723c061e6f193aee0ad8a07e5f27000ede421955a
COPY engines/camoucat/bake_browser.py /opt/bake_browser.py
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# One layer: fetch, bake the Windows fontconfig, delete the font groups the Windows
# identity does not read (bake_browser.py), so the deleted files never land in a layer.
RUN camoucat fetch \
    && case "$(uname -m)" in \
         x86_64) sha8=712e6b1c ;; \
         aarch64) sha8=c3e1fb4a ;; \
         *) echo "unsupported arch $(uname -m)" >&2; exit 1 ;; \
       esac \
    && dirs="$(find /opt/cache/camoucat/browsers/official -mindepth 1 -maxdepth 1 -type d)" \
    && test "$(wc -l <<<"$dirs")" = 1 \
    && [[ "$dirs" == *"-${sha8}" ]] \
    && python /opt/bake_browser.py \
    && rm /opt/bake_browser.py \
    && chmod -R a+rX /opt/cache

COPY render_contract /app/render_contract
COPY engines/camoucat/sidecar /app/sidecar

RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin appuser
USER 1000:1000

EXPOSE 8080
# tini is PID 1 (reaps Firefox and Xvfb children). Run read-only: --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:size=256m
HEALTHCHECK --interval=15s --timeout=3s --start-period=30s \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status != 200)"]
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "sidecar.main"]
