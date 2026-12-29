#!/bin/sh
# modules.sh <library> <path> <folder>: the call client and meowcaller for one of the two libraries.
# meowcaller is written for hypermeow. For whatsmeow its imports are pointed there; that is the only change.
set -e
VERSION=v0.0.0-20261208073839-59cb69003f2b; here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$3/meowcaller"; cd "$3"
for f in calls.go memstore.go; do sed "s#LIBRARY#$2#" "$here/$f" > $f; done
cp "$here/$1.mod" go.mod; cp "$here/$1.sum" go.sum
from=$(cd / && go mod download -json "github.com/purpshell/meowcaller@$VERSION" | sed -n 's/^\t"Dir": "\(.*\)",$/\1/p')
cp -R "$from/." meowcaller/; chmod -R u+w meowcaller
if [ "$1" = whatsmeow ]; then
  find meowcaller -name '*.go' -exec sed -i.bak "s#github.com/polymorfa/hypermeow#$2#g" {} +; find meowcaller -name '*.bak' -delete
  sed -i.bak '/github.com\/polymorfa\//d' meowcaller/go.mod; rm meowcaller/go.mod.bak
fi
