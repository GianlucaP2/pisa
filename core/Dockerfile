# SPDX-License-Identifier: AGPL-3.0-only
# Pisa Core image: one image, several processes (pisa serve-api, pisa worker, pisa migrate).
# Multi-arch: linux/amd64 and linux/arm64 (a Raspberry Pi 4/5 on a 64-bit OS), built with
#   docker buildx build --platform linux/amd64,linux/arm64 core
# Nothing here is architecture-specific: both bases are multi-arch indexes and every locked wheel has an
# aarch64 build. Base images pinned by the index digest (the tag says which; bump both together, as relay/).
# The voice models' source (see the models step below): the release workflows pass pisa's own 0.1.15 image by
# digest; a build without it copies an empty folder and the fetch downloads the models.
ARG VOICE_MODELS_IMAGE=no-voice-models
FROM scratch AS no-voice-models
WORKDIR /app/models/voice
FROM ${VOICE_MODELS_IMAGE} AS voice-models

FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS base
COPY --from=ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
WORKDIR /app

# PyICU (dates, 2.11) has no wheel: it is built against libicu-dev here. The compiler goes after the build; the
# ICU libraries stay, since the extension links to them at run time.
RUN apt-get update && apt-get install -y --no-install-recommends g++ pkg-config libicu-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY pisa ./pisa
RUN uv sync --frozen --no-dev \
    && apt-get purge -y --auto-remove g++ pkg-config \
    && rm -rf /var/lib/apt/lists/*

# The executor's suite stamp, written here so it names this image's own worker binary (it differs per
# architecture). CI runs the same command after the tests (.github/workflows/pisa-ci.yml); an image is only
# built from a green commit. Without the stamp the executor stays off.
# (pisa_tools is not in the image, so this calls what that module calls.)
RUN /app/.venv/bin/python -c "from pisa.brain import executor_stamp as s; s.write(s.worker_binary())"

# The user-voice gate's ONNX models (speaker embeddings, VAD, end of turn), checked against their pinned
# SHA-256 (pisa/connectors/voice_models.py); never at request time. ≈ 36 MB. A release build copies them from
# VOICE_MODELS_IMAGE (pisa's own 0.1.15 image by digest: an upstream release asset was replaced on 7 Dec 2026
# and no longer matches its pin), and the fetch below finds each one present with its pinned checksum and
# downloads nothing; a file that doesn't match fails the build. Without it the fetch downloads them.
COPY --from=voice-models /app/models/voice/ /app/models/voice/
RUN /app/.venv/bin/python -m pisa.connectors.voice_models /app/models/voice

# a home directory: `pisa client` keeps its key in ~/.config/pisa
RUN useradd --system --uid 10001 --create-home pisa
# the perception store's encrypted copies (PISA_PERCEPTION_BLOBS): docker fills a new named volume from this
# folder, so the volume starts as the runtime user's alone
RUN mkdir -p /var/lib/pisa/perception \
    && chown pisa:pisa /var/lib/pisa/perception \
    && chmod 700 /var/lib/pisa/perception
USER pisa
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health').status==200 else 1)" || exit 1
CMD ["pisa", "serve-api"]
