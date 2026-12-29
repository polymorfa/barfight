# The clients of this repository with the SQL stores that each library ships. Built on top of the image of the message results, which stays as it is.
ARG BASE
ARG GO_IMAGE
ARG RUST_IMAGE
ARG NODE_IMAGE

FROM ${GO_IMAGE} AS go
WORKDIR /src
COPY clients/go/ sets/stores/go/ ./
RUN set -e; grep -q 'container := newMemContainer(logger{})' main.go; sed -i 's/container := newMemContainer(logger{})/container := openStore()/' main.go; \
    for lib in whatsmeow:go.mau.fi/whatsmeow hypermeow:github.com/polymorfa/hypermeow; do \
      name=${lib%%:*}; path=${lib#*:}; mkdir -p "/build/$name" /out; \
      for f in main.go memstore.go store.go; do sed "s#LIBRARY#$path#" $f > "/build/$name/$f"; done; \
      if [ -f $name.store.go ]; then cp $name.store.go "/build/$name/extra.go"; fi; \
      cp $name.mod "/build/$name/go.mod"; cp $name.sum "/build/$name/go.sum"; \
      (cd "/build/$name" && CGO_ENABLED=1 GOFLAGS=-mod=readonly go build -trimpath -o "/out/$name" .); \
    done

FROM ${RUST_IMAGE} AS rust
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev make pkg-config
WORKDIR /src
COPY clients/rust/ ./
COPY sets/stores/rust/store.rs /store.rs
RUN set -e; grep -q 'with_backend_arc(Arc::new(InMemoryBackend::new()))' src/main.rs; \
    sed -i 's/with_backend_arc(Arc::new(InMemoryBackend::new()))/with_backend_arc(backend().await?)/' src/main.rs; cat /store.rs >> src/main.rs; \
    cargo build --release --locked; mkdir /out; cp target/release/rust-client /out/whatsapp-rust

FROM ${NODE_IMAGE} AS npm
WORKDIR /stores
COPY sets/stores/node/ ./
RUN npm ci --ignore-scripts --omit=dev --omit=peer --legacy-peer-deps --no-audit --no-fund

FROM ${BASE}
USER 0
COPY --from=go /out/ /app/bin/
COPY --from=rust /out/ /app/bin/
COPY --from=npm /stores/ /app/clients/node/stores/
COPY sets/run.py /app/sets/
# The harness finds a library by its folder. These folders hold the library with another store, and nothing else.
RUN set -e; cd /app/clients/node; ln -s ../../libs/zapo/node_modules/zapo-js stores/node_modules/zapo-js; \
    wrap() { mkdir -p "libs/$1/node_modules/$2/$3"; echo '{"type":"module"}' > "libs/$1/node_modules/$2/package.json"; echo "export * from '/app/clients/node/stores/$4.mjs'" > "libs/$1/node_modules/$2/$3/index.js"; }; \
    for s in sqlite postgres; do wrap "baileys-7.4.0+$s" baileys lib "baileys-$s"; \
      sed "s#/libs/baileys-7.4.0/#/libs/baileys-7.4.0-build-2/#" "stores/baileys-$s.mjs" > "stores/baileys-build-2-$s.mjs"; wrap "baileys-7.4.0-build-2+$s" baileys lib "baileys-build-2-$s"; \
      wrap "zapo+$s" zapo-js dist/esm "zapo-$s"; done; \
    mkdir -p /work/store; chown -R 1000:1000 /work; chmod -R a+rX /app
USER 1000:1000
ENTRYPOINT ["python3", "-B", "/app/sets/run.py"]
