# The image with every client and the harness. All base images come from versions.json (see bench.py build).
# Dependencies are only ever installed and run inside containers, never on the machine that starts them.
ARG NODE_IMAGE
ARG BUN_IMAGE
ARG GO_IMAGE
ARG RUST_IMAGE

FROM ${GO_IMAGE} AS go
WORKDIR /src
COPY clients/go/ ./
RUN set -e; for lib in whatsmeow:go.mau.fi/whatsmeow hypermeow:github.com/polymorfa/hypermeow; do \
      name=${lib%%:*}; path=${lib#*:}; mkdir -p "/build/$name" /out; \
      for f in main.go memstore.go; do sed "s#LIBRARY#$path#" $f > "/build/$name/$f"; done; \
      cp $name.mod "/build/$name/go.mod"; cp $name.sum "/build/$name/go.sum"; \
      (cd "/build/$name" && CGO_ENABLED=0 GOFLAGS=-mod=readonly go build -trimpath -o "/out/$name" .); \
    done

FROM ${RUST_IMAGE} AS rust
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make pkg-config
WORKDIR /src
COPY clients/rust/ ./
RUN cargo build --release --locked && mkdir /out && cp target/release/rust-client /out/whatsapp-rust

FROM ${NODE_IMAGE} AS npm
WORKDIR /libs
COPY clients/node/libs/ ./
RUN set -e; for d in */; do (cd "$d" && npm ci --ignore-scripts --omit=dev --omit=peer --legacy-peer-deps --no-audit --no-fund); done

FROM ${BUN_IMAGE} AS bun

# Versions of Baileys that are not on npm yet, from a pinned commit of its public repository. Empty when versions.json names no commit.
FROM ${NODE_IMAGE} AS node
FROM ${RUST_IMAGE} AS source
ARG SOURCE_BUILDS=""
COPY --from=node /usr/local/ /usr/node/
COPY clients/node/from-source.sh /
RUN PATH="/usr/node/bin:$PATH" /from-source.sh "$SOURCE_BUILDS" /out

FROM ${NODE_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
COPY --from=go /out/ /app/bin/
COPY --from=rust /out/ /app/bin/
COPY --from=npm /libs/ /app/clients/node/libs/
COPY --from=source /out/ /app/clients/node/libs/
COPY clients/node/*.mjs clients/node/*.cjs /app/clients/node/
COPY harness/ /app/harness/
RUN python3 /app/harness/pool.py /app/pool && chmod -R a+rX /app
USER 1000:1000
WORKDIR /work
ENTRYPOINT ["python3", "-B", "/app/harness/run.py"]
