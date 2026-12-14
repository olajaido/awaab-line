# syntax=docker/dockerfile:1.7
# Awaab Line voice server. Multi-stage, non-root, pinned base. Build for ARM64 (Fargate Graviton):
#   docker buildx build --platform linux/arm64 -t awaab-line:$(git rev-parse --short HEAD) .
ARG PYTHON_IMAGE=python:3.12.11-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY relay_core ./relay_core
COPY awaab ./awaab
RUN pip install --no-compile '.[aws]'

FROM ${PYTHON_IMAGE}
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080
USER 10001
EXPOSE 8080
# Live calls get up to 110 s to finish when a task is replaced (ECS stopTimeout is 120 s).
CMD ["sh", "-c", "exec uvicorn --factory awaab.server:create --host 0.0.0.0 --port \"$PORT\" --proxy-headers --forwarded-allow-ips '*' --ws-ping-interval 20 --timeout-graceful-shutdown 110"]
