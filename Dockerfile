# Pinned by digest (ADS-63): a tag moves, and two builds weeks apart would run different
# bases with no diff to show for it. To upgrade, look up the new digest and change it here.
# What ships is authortools-metaapi's armavita/Dockerfile, which builds this repo at a pinned
# commit on its own base. This file is for CI's image check and local runs, so it uses the
# same base as metaapi (ADS-254): change the two together.
FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS armavita-runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /opt/armavita

# uv itself, pinned by version and digest, from Astral's image (no pip-installed, unpinned uv).
COPY --from=ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c /uv /usr/local/bin/uv

# Dependencies come from uv.lock, hash-checked, so the image gets exactly the versions the
# tests ran against (ADS-63: the old `-e .` install re-resolved floors like requests>=2.32.3).
# Every dependency ships wheels, so no compiler is installed.
COPY pyproject.toml uv.lock README.md ./
RUN uv export --frozen --no-dev --no-emit-project --format requirements-txt -o /tmp/requirements.lock \
    && uv pip install --system --require-hashes --requirement /tmp/requirements.lock \
    && rm /tmp/requirements.lock

# Then the project itself, without touching the locked dependencies. The build backend
# (pyproject's "build" group) comes from uv.lock with hashes too, and --no-build-isolation
# builds with it, so no unpinned hatchling is fetched for the build (ADS-233).
COPY src ./src
COPY scripts ./scripts
RUN uv export --frozen --only-group build --no-emit-project --format requirements-txt -o /tmp/build.lock \
    && uv pip install --system --require-hashes --requirement /tmp/build.lock \
    && rm /tmp/build.lock \
    && uv pip install --system --no-deps --no-build-isolation .

ENV PYTHONPATH=/opt/armavita/src

# Run as an unprivileged user rather than root.
RUN useradd --create-home --uid 10001 armavita
USER armavita

ENTRYPOINT ["python", "-m", "armavita_meta_ads_mcp"]
