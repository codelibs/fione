# Fione: the web UI, the REST API and the job runner in one container (data under /data).
#
#   docker build -f docker/Dockerfile --build-arg FIONE_IMAGE_TAG=<version> \
#       -t ghcr.io/codelibs/fione:<version> .
#
# Usually built and started by docker/compose.yaml, with SeaweedFS as the object storage.
# FIONE_IMAGE_TAG is recorded in every trained model; the serving image
# (docker/Dockerfile.serving) must be built with the same value to load those models.

# A stage of its own, not COPY --from=<image>: Dependabot updates FROM lines only.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12.16-slim-trixie AS build

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_NO_CACHE=1

# The locked runtime dependencies first (no dev group: no pytest, no Playwright), so that a
# source change does not reinstall them. The project itself runs from src/ (PYTHONPATH).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ src/
# COPY keeps the modes of the checkout: one made under a strict umask (077) would leave the
# code unreadable to the user the image runs as (every start fails to import fione); the modes
# are set either way, so a loose one (000) leaves no code that user can write.
RUN chmod -R u=rwX,go=rX pyproject.toml uv.lock src && python -m compileall -q src


FROM python:3.12.16-slim-trixie

ARG FIONE_IMAGE_TAG=dev

# procps: `ps`, which the job runner uses to tell its own orphaned workers from other
# processes. libgomp1: the OpenMP runtime LightGBM and XGBoost need. upgrade: the Debian
# fixes released since the base image was built.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends procps libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Not root. /data is the volume: the database, the secret key, local objects and the temp
# files of uploads and imports (TMPDIR), which can need about twice the upload size.
RUN useradd --uid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin fione \
    && install -d -o fione -g fione /data /data/tmp

# The network that turns an uploaded ZIP of images into features (DINOv2 ViT-S/14, see
# docker/image-model-NOTICE): fetched at one revision and checked, as the code runs no other file.
# The folders are made first: one that ADD or COPY makes would take the mode of its file.
RUN install -d -m 0755 /app /app/models
ADD --chmod=0644 --checksum=sha256:f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a \
    https://huggingface.co/onnx-community/dinov2-small/resolve/8b1f705a3a7f6f062f6bdd21986c1583d3ef105d/onnx/model.onnx \
    /app/models/dinov2-small.onnx
COPY --chmod=0644 docker/image-model-NOTICE /app/models/NOTICE
COPY --chmod=0644 LICENSE /app/models/LICENSE
COPY --from=build /app /app
# Fione's own licence, and the notices of the dictionary that its package leaves out.
COPY --chmod=0644 LICENSE NOTICE /app/
COPY --chmod=0644 docker/sudachidict-NOTICE /app/
COPY --chmod=0755 docker/fione-entrypoint.sh /usr/local/bin/fione-entrypoint

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    HOME=/data \
    FIONE_DATA_DIR=/data \
    TMPDIR=/data/tmp \
    FIONE_IMAGE_MODEL_PATH=/app/models/dinov2-small.onnx \
    FIONE_IMAGE_TAG=${FIONE_IMAGE_TAG}

LABEL org.opencontainers.image.source="https://github.com/codelibs/fione" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${FIONE_IMAGE_TAG}"

USER 10001
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/api/v1/health', timeout=3)"]

ENTRYPOINT ["fione-entrypoint"]
