#!/bin/sh
# from-source.sh "NAME=COMMIT ..." OUT: builds Baileys from commits of its public repository, for versions that are not on npm yet.
# Runs only inside `docker build`. The result has the same layout as an installation from npm; dependencies are those of the commit's own lock file.
set -eu
mkdir -p "$2"; [ -n "$1" ] || exit 0
apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates curl gcc libc6-dev pkg-config >/dev/null
arch=$(uname -m)
case $arch in
  aarch64) sum=81d46b86b10876ab615eec67e09fcc5615115a7b189cfe3d466725ee36c46ac2 ;;
  x86_64) sum=50b9fa62b9abea752da92ec57e0c555fee578760cd237c40107957715d2976ba ;;
esac
curl -fsSL "https://github.com/WebAssembly/binaryen/releases/download/version_129/binaryen-version_129-$arch-linux.tar.gz" -o /tmp/binaryen.tar.gz
echo "$sum  /tmp/binaryen.tar.gz" | sha256sum -c - && tar -xzf /tmp/binaryen.tar.gz -C /opt
cargo install -q wasm-pack --version 0.13.1 --locked
export PATH="/opt/binaryen-version_129/bin:$PATH" BAILEYS_CORE_SKIP_PREBUILT=1 COREPACK_ENABLE_DOWNLOAD_PROMPT=0
corepack enable pnpm
for x in $1; do
  name=${x%%=*}; commit=${x#*=}; src=/src/$name
  git init -q "$src"; cd "$src"
  git fetch -q --depth 1 https://github.com/WhiskeySockets/Baileys.git "$commit"
  git checkout -q --detach FETCH_HEAD; [ "$(git rev-parse HEAD)" = "$commit" ]
  pnpm install --frozen-lockfile --ignore-scripts
  pnpm --filter baileys-core build
  pnpm build
  pnpm --filter baileys deploy --legacy --prod --ignore-scripts "$2/$name/node_modules/baileys"
done
