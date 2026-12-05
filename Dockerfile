FROM golang:1.24-bookworm AS mc-build
WORKDIR /source
RUN git init \
    && git remote add origin https://github.com/minio/mc.git \
    && git fetch --depth=1 origin b00526b153a31b36767991a4f5ce2cced435ee8e \
    && git checkout --detach FETCH_HEAD \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/mc .

FROM python:3.12-slim

ARG TARGETARCH
ARG INSTALL_DEV=false
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mc-build /out/mc /usr/local/bin/mc
COPY --from=mc-build /source/LICENSE /licenses/MC-LICENSE

WORKDIR /app
COPY pyproject.toml README.md ./
COPY app ./app
COPY mcp_server ./mcp_server
COPY migrations ./migrations
COPY alembic.ini ./
COPY scripts ./scripts
COPY tests ./tests
RUN if [ "$INSTALL_DEV" = "true" ]; then pip install '.[dev,legacy]'; else pip install '.[legacy]'; fi
RUN chmod +x scripts/start.sh scripts/create_readonly_user.sh

EXPOSE 8000
ENTRYPOINT ["./scripts/start.sh"]
