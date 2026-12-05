# Rebuild the foundation's exact source releases; vendor binary/image downloads
# are no longer a reliable installation source. Keep the AGPL source/license.
FROM golang:1.24-bookworm AS mc-build
WORKDIR /source
RUN git init \
    && git remote add origin https://github.com/minio/mc.git \
    && git fetch --depth=1 origin b00526b153a31b36767991a4f5ce2cced435ee8e \
    && git checkout --detach FETCH_HEAD \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/mc .

FROM golang:1.24-bookworm AS server-build
WORKDIR /source
RUN git init \
    && git remote add origin https://github.com/minio/minio.git \
    && git fetch --depth=1 origin 0d7408fc9969caf07de6a8c3a84f9fbb10a6739e \
    && git checkout --detach FETCH_HEAD \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/minio .

FROM debian:bookworm-slim AS client
COPY --from=mc-build /out/mc /usr/bin/mc
COPY --from=mc-build /source/LICENSE /licenses/MC-LICENSE
COPY --from=mc-build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
ENTRYPOINT ["mc"]

FROM debian:bookworm-slim AS server
COPY --from=server-build /out/minio /usr/bin/minio
COPY --from=server-build /source/LICENSE /licenses/MINIO-LICENSE
COPY --from=mc-build /out/mc /usr/bin/mc
COPY --from=mc-build /source/LICENSE /licenses/MC-LICENSE
COPY --from=mc-build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
ENV MINIO_UPDATE=off
ENTRYPOINT ["minio"]
