#!/bin/sh
# source.sh COMMIT OUT: builds one commit of Baileys and its Rust core from source. The steps are those of clients/node/from-source.sh; downloads are tried again.
set -eu
again() { "$@" || { sleep 5; "$@"; } || { sleep 15; "$@"; }; }
export PATH="/opt:/opt/binaryen-version_129/bin:$PATH" BAILEYS_CORE_SKIP_PREBUILT=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0 CARGO_NET_RETRY=5
corepack enable pnpm
git init -q /src/baileys; cd /src/baileys
again git fetch -q --depth 1 https://github.com/WhiskeySockets/Baileys.git "$1"
git checkout -q --detach FETCH_HEAD; [ "$(git rev-parse HEAD)" = "$1" ]
(cd packages/core && again rustup show >/dev/null && again cargo fetch --locked --target wasm32-unknown-unknown)
again pnpm install --frozen-lockfile --ignore-scripts
pnpm --filter baileys-core build
pnpm build
again pnpm --filter baileys deploy --legacy --prod --ignore-scripts "$2/node_modules/baileys"
cd "$2" && echo "$1" > COMMIT
node -e 'import("./node_modules/baileys/lib/index.js").then(m => { if (typeof (m.makeWASocket ?? m.default) !== "function") throw new Error("no makeWASocket"); console.log("loads"); process.exit(0) })'
