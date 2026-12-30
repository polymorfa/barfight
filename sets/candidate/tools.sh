#!/bin/sh
# The tools for building Baileys, in the versions of clients/node/from-source.sh. wasm-pack is the project's own binary instead of a new build of it. Only for arm64, the machine of the measurements.
set -eu
get() { curl -fsSL --retry 5 --retry-all-errors "$1" -o "$2"; echo "$3  $2" | sha256sum -c -; }
apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates curl gcc libc6-dev pkg-config >/dev/null
get https://github.com/WebAssembly/binaryen/releases/download/version_129/binaryen-version_129-aarch64-linux.tar.gz /tmp/binaryen.tar.gz 81d46b86b10876ab615eec67e09fcc5615115a7b189cfe3d466725ee36c46ac2
get https://github.com/wasm-bindgen/wasm-pack/releases/download/v0.13.1/wasm-pack-v0.13.1-aarch64-unknown-linux-musl.tar.gz /tmp/wasm-pack.tar.gz 2e65038769f8bbaa5fc237ad4bb523e692df99458cbd3e3d92525b89d8762379
tar -xzf /tmp/binaryen.tar.gz -C /opt; tar -xzf /tmp/wasm-pack.tar.gz -C /opt --strip-components 1
