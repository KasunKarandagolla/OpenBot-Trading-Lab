FROM rust:1.92.0-bookworm@sha256:e90e846de4124376164ddfbaab4b0774c7bdeef5e738866295e5a90a34a307a2 AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY vendor ./vendor
COPY crates ./crates
COPY src ./src
COPY tests ./tests
COPY fixtures ./fixtures
RUN cargo test --workspace --release --locked && cargo build --release --locked --bin jackal-collector

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
WORKDIR /app
RUN mkdir -p /data && chown 65534:65534 /data
COPY --from=builder /build/target/release/jackal-collector /app/jackal-collector
USER 65534:65534
ENV PORT=8080 DATA_DIR=/data SEAL_WORKER=threaded SEAL_GZIP_LEVEL=6
EXPOSE 8080
# Liveness probe against the always-responsive /health endpoint (process
# alive; the watchdog owns recovery). /readyz is the readiness signal and
# must not be used here: it legitimately 503s during recoverable halts.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD bash -c 'exec 3<>/dev/tcp/127.0.0.1/${PORT:-8080}; printf "GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n" >&3; head -n 1 <&3 | grep -q " 200 "'
CMD ["/app/jackal-collector"]
