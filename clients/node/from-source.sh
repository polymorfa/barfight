#!/bin/sh
# from-source.sh tools        installs what a build of Baileys needs
# from-source.sh COMMIT OUT ID   builds Baileys from one commit of its public repository, for versions that are not on npm yet.
# Runs only inside `docker build`. The result has the same layout as an installation from npm; dependencies are those of the commit's own lock file.
set -eu
again() { "$@" || { sleep 5; "$@"; } || { sleep 15; "$@"; }; }
if [ "$1" = tools ]; then
  get() { curl -fsSL --retry 5 --retry-all-errors "$1" -o "$2"; echo "$3  $2" | sha256sum -c -; }
  apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates curl gcc libc6-dev pkg-config >/dev/null
  arch=$(uname -m)
  case $arch in
    aarch64) sum=81d46b86b10876ab615eec67e09fcc5615115a7b189cfe3d466725ee36c46ac2 ;;
    x86_64) sum=50b9fa62b9abea752da92ec57e0c555fee578760cd237c40107957715d2976ba ;;
  esac
  get "https://github.com/WebAssembly/binaryen/releases/download/version_129/binaryen-version_129-$arch-linux.tar.gz" /tmp/binaryen.tar.gz $sum
  tar -xzf /tmp/binaryen.tar.gz -C /opt
  if [ "$arch" = aarch64 ]; then # the project's own binary instead of a new build of it
    get https://github.com/wasm-bindgen/wasm-pack/releases/download/v0.13.1/wasm-pack-v0.13.1-aarch64-unknown-linux-musl.tar.gz /tmp/wasm-pack.tar.gz 2e65038769f8bbaa5fc237ad4bb523e692df99458cbd3e3d92525b89d8762379
    tar -xzf /tmp/wasm-pack.tar.gz -C /opt/binaryen-version_129/bin --strip-components 1
  else cargo install -q wasm-pack --version 0.13.1 --locked; fi
  exit 0
fi
export PATH="/opt/binaryen-version_129/bin:$PATH" BAILEYS_CORE_SKIP_PREBUILT=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0 CARGO_NET_RETRY=5
corepack enable pnpm
git init -q /src/baileys; cd /src/baileys
again git fetch -q --depth 1 https://github.com/WhiskeySockets/Baileys.git "$1"
git checkout -q --detach FETCH_HEAD; [ "$(git rev-parse HEAD)" = "$1" ]
again pnpm install --frozen-lockfile --ignore-scripts
# The Rust core takes most of the time and rarely changes. It is kept under the hashes of its sources and of the lock file; ID stands for the tools.
core="$(git rev-parse HEAD:packages/core)-$(git rev-parse HEAD:pnpm-lock.yaml)-$3.tar"; mkdir -p /core-out
if [ -f "/core/$core" ]; then tar -xf "/core/$core" -C packages/core; echo "core: kept"
else
  (cd packages/core && again rustup show >/dev/null && again cargo fetch --locked --target wasm32-unknown-unknown)
  pnpm --filter baileys-core build
  tar -cf "/core-out/$core" -C packages/core dist pkg THIRD_PARTY_LICENSES.md; echo "core: built"
fi
pnpm build
again pnpm --filter baileys deploy --legacy --prod --ignore-scripts "$2/node_modules/baileys"
cd "$2" && node -e 'import("./node_modules/baileys/lib/index.js").then(m => { if (typeof (m.makeWASocket ?? m.default) !== "function") throw new Error("no makeWASocket"); process.exit(0) })'
