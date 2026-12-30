# The clients and the harness. All base images come from versions.json. `bench.py build` first makes one part per library, side by side, and keeps each until its own files or pins change;
# then it puts the parts together. Dependencies are only ever installed and run inside containers, never on the machine that starts them.
ARG NODE_IMAGE
ARG BUN_IMAGE
ARG GO_IMAGE
ARG RUST_IMAGE

# ---- one library from the Go proxy
FROM ${GO_IMAGE} AS go
ARG LIB
ARG PACKAGE
WORKDIR /src
COPY clients/go/ ./
RUN set -e; mkdir -p /build /out; for f in main.go memstore.go; do sed "s#LIBRARY#$PACKAGE#" $f > "/build/$f"; done; \
    cp "$LIB.mod" /build/go.mod; cp "$LIB.sum" /build/go.sum; cd /build && CGO_ENABLED=0 GOFLAGS=-mod=readonly go build -trimpath -o "/out/$LIB" .
FROM scratch AS part-go
COPY --from=go /out/ /bin/

# ---- the library from crates.io
FROM ${RUST_IMAGE} AS rust
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make pkg-config
WORKDIR /src
COPY clients/rust/ ./
RUN cargo build --release --locked && mkdir /out && cp target/release/rust-client /out/whatsapp-rust
FROM scratch AS part-crates.io
COPY --from=rust /out/ /bin/

# ---- one library from npm
FROM ${NODE_IMAGE} AS npm
ARG LIB
WORKDIR /libs
COPY clients/node/libs/${LIB}/ ./${LIB}/
RUN cd "$LIB" && npm ci --ignore-scripts --omit=dev --omit=peer --legacy-peer-deps --no-audit --no-fund
FROM scratch AS part-npm
COPY --from=npm /libs/ /clients/node/libs/

# ---- one version of Baileys that is not on npm yet, from a pinned commit of its public repository
FROM ${NODE_IMAGE} AS node
FROM ${RUST_IMAGE} AS source
COPY --from=node /usr/local/ /usr/node/
COPY clients/node/from-source.sh /
RUN PATH="/usr/node/bin:$PATH" sh /from-source.sh tools
COPY parts/core/ /core/
ARG LIB
ARG COMMIT
ARG CORE
RUN PATH="/usr/node/bin:$PATH" sh /from-source.sh "$COMMIT" "/out/$LIB" "$CORE"
FROM scratch AS part-git
COPY --from=source /out/ /clients/node/libs/
COPY --from=source /core-out/ /core/

# ---- everything together
FROM ${BUN_IMAGE} AS bun
FROM ${NODE_IMAGE} AS clients
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
COPY parts/all/ /app/
COPY clients/node/*.mjs clients/node/*.cjs /app/clients/node/
COPY harness/ /app/harness/
# zapo falls back to plain JavaScript without a word when its optional module does not load, so the build fails instead. The plain one must not have it
RUN for r in node bun; do for l in zapo zapo-native; do LIB=$l "$r" -e 'const l = process.env.LIB; import(`/app/clients/node/libs/${l}/node_modules/zapo-js/dist/esm/crypto/nativeBackend.js`).then(m => { const there = !!m.resolveNativeCryptoBackend()?.x25519ScalarMult; if (there !== (l === "zapo-native")) throw new Error(`${l}: native module ${there ? "loaded" : "did not load"}`); console.log(`${l}: as it should be`) }).catch(e => { console.error(e.message); process.exit(1) })' || exit 1; done; done
# The Baileys builds must run with the packages of their own commit, not with those on npm
RUN for r in node bun; do "$r" /app/clients/node/source-check.mjs /app/clients/node/libs/baileys-7.4.0* || exit 1; done
RUN python3 /app/harness/pool.py /app/pool && chmod -R a+rX /app
USER 1000:1000
WORKDIR /work
ENTRYPOINT ["python3", "-B", "/app/harness/run.py"]
