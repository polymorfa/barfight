# The clients for voice calls. Built on top of the image of the message results, which stays as it is.
ARG BASE
ARG GO_IMAGE
ARG RUST_IMAGE
ARG NODE_IMAGE

FROM ${GO_IMAGE} AS go
WORKDIR /src
COPY clients/go/memstore.go sets/calls/go/ ./
RUN set -e; mkdir /out; for lib in whatsmeow:go.mau.fi/whatsmeow hypermeow:github.com/polymorfa/hypermeow; do name=${lib%%:*}; \
      sh modules.sh "$name" "${lib#*:}" "/build/$name"; (cd "/build/$name" && CGO_ENABLED=0 GOFLAGS=-mod=readonly go build -trimpath -o "/out/$name" .); \
    done

FROM ${RUST_IMAGE} AS rust
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ libc6-dev make cmake pkg-config
WORKDIR /src
COPY sets/calls/rust/ ./
RUN cargo build --release --locked && mkdir /out && cp target/release/rust-calls /out/whatsapp-rust

FROM ${NODE_IMAGE} AS npm
WORKDIR /node
COPY sets/calls/node/ ./
RUN set -e; for d in baileys zapo; do (cd $d && npm ci --ignore-scripts --omit=dev --omit=peer --legacy-peer-deps --no-audit --no-fund); done; node pin.mjs; \
    mkdir -p zapo-calls/dist/esm; mv zapo-calls.mjs zapo-calls/dist/esm/index.js; echo '{"type":"module"}' > zapo-calls/package.json

FROM ${BASE}
USER 0
RUN apt-get update && apt-get install -y --no-install-recommends python3-numpy && rm -rf /var/lib/apt/lists/*
COPY --from=go /out/ /app/calls/bin/
COPY --from=rust /out/ /app/calls/bin/
COPY --from=npm /node/ /app/calls/node/
COPY sets/calls/*.py sets/calls/speech.pcm /app/calls/
RUN mkdir /app/calls/audio && python3 -B /app/calls/fixture.py /app/calls/audio && python3 -B /app/calls/selftest.py /app/calls/audio && chmod -R a+rX /app
USER 1000:1000
ENTRYPOINT ["python3", "-B", "/app/calls/run.py"]
