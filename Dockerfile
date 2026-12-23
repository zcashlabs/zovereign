# syntax=docker/dockerfile:1
FROM docker.io/library/rust:1.99-bookworm@sha256:e6f2cff35d0f309acf8433b4f05878ed77092602c5065cc81801177da0bb3a9c AS ztreamer
RUN apt-get update \
    && apt-get install -y --no-install-recommends libclang-dev protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
# v0.4.4 (embeds Zakura 1.10.0); build natively for each target architecture from the pinned source archive.
ADD --checksum=sha256:c8a420ffd1925ffdc5437a0ccefefd760ec02f35ae9ff516f8848d4ad9a356f0 https://codeload.github.com/zcashlabs/ztreamer/tar.gz/121360607b4a5a15a5bfff57fd558a1f10d9a80e /tmp/ztreamer.tar.gz
RUN tar -xzf /tmp/ztreamer.tar.gz --strip-components=1 -C /src \
    && rm /tmp/ztreamer.tar.gz
ARG ZTREAMER_PROFILE=maxperf
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,target=/src/target,sharing=locked \
    cargo build --locked --profile "${ZTREAMER_PROFILE}" --package ztreamerd \
    && install -D "target/${ZTREAMER_PROFILE}/ztreamerd" /out/usr/local/bin/ztreamerd
COPY docker/extract.rs /tmp/extract.rs
RUN rustc --edition=2021 -D warnings -C opt-level=3 -C strip=symbols \
        /tmp/extract.rs -o /out/usr/local/bin/zovereign-extract \
    && rm /tmp/extract.rs

FROM fullstorydev/grpcurl:v1.9.3@sha256:085e183ca334eb4e81ca81ee12cbb2b2737505d1d77f5e33dabc5d066593d998 AS grpcurl
FROM zakuracore/zakura:1.10.0@sha256:984265446e90b9b8a12ad9f4834161314a0b29cfd185660a2ec55ad5abd29b31

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 zstd tini ca-certificates eatmydata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ztreamer /out/usr/local/bin/ztreamerd /usr/local/bin/ztreamerd
COPY --from=ztreamer /out/usr/local/bin/zovereign-extract /usr/local/bin/zovereign-extract
COPY --from=grpcurl /bin/grpcurl /usr/local/bin/grpcurl
COPY docker/stack.py /opt/zovereign/stack.py
RUN zakurad --version && ztreamerd --version && zovereign-extract --version && grpcurl --version && eatmydata true

ENV DATA_DIR=/data \
    ZAKURA_VERSION=1.10.0 \
    ZAKURA_DB_MAJOR=35 \
    ZTREAMER_VERSION=v0.4.4 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/zovereign
VOLUME ["/data"]
EXPOSE 8233 9067
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=15s --timeout=30s --start-period=24h --retries=3 \
    CMD ["python3", "/opt/zovereign/stack.py", "health"]
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/zovereign/stack.py"]
CMD ["run"]
