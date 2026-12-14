# syntax=docker/dockerfile:1
FROM docker.io/library/rust:1.99-bookworm@sha256:e6f2cff35d0f309acf8433b4f05878ed77092602c5065cc81801177da0bb3a9c AS ztreamer
RUN apt-get update \
    && apt-get install -y --no-install-recommends libclang-dev protobuf-compiler \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
# v0.4.3-nu8; build natively for each target architecture from the pinned source archive.
ADD --checksum=sha256:90c6d307618d06b96473234703727e5f8c817ace28c9907b974bba4e2d01f831 https://codeload.github.com/zcashlabs/ztreamer/tar.gz/0f69fd2690fe3344ec0f54d095004760ceeb88ed /tmp/ztreamer.tar.gz
RUN tar -xzf /tmp/ztreamer.tar.gz --strip-components=1 -C /src \
    && rm /tmp/ztreamer.tar.gz
ARG ZTREAMER_PROFILE=maxperf
RUN --mount=type=cache,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,target=/src/target,sharing=locked \
    cargo build --locked --profile "${ZTREAMER_PROFILE}" --package ztreamerd \
    && install -D "target/${ZTREAMER_PROFILE}/ztreamerd" /out/usr/local/bin/ztreamerd

FROM fullstorydev/grpcurl:v1.9.3@sha256:085e183ca334eb4e81ca81ee12cbb2b2737505d1d77f5e33dabc5d066593d998 AS grpcurl
FROM zakuracore/zakura:1.9.3@sha256:4a83b6701f6ac655bd09ee8ab051814638680da807a66148e4193c6d02e3ab00

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 zstd tini ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ztreamer /out/usr/local/bin/ztreamerd /usr/local/bin/ztreamerd
COPY --from=grpcurl /bin/grpcurl /usr/local/bin/grpcurl
COPY docker/stack.py /opt/zovereign/stack.py
RUN zakurad --version && ztreamerd --version && grpcurl --version

ENV DATA_DIR=/data \
    ZAKURA_VERSION=1.9.3 \
    ZAKURA_DB_MAJOR=35 \
    ZTREAMER_VERSION=v0.4.3-nu8 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/zovereign
VOLUME ["/data"]
EXPOSE 8233 9067
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=30s --start-period=24h --retries=3 \
    CMD ["python3", "/opt/zovereign/stack.py", "health"]
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/opt/zovereign/stack.py"]
CMD ["run"]
