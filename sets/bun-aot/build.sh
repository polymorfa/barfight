#!/bin/sh
# Compiles clients/node/client.mjs once per library, with and without --aot. The only change to the client: it names the library by a fixed path,
# because the compiler has to see what it compiles. The guard comes first, as with `-r`.
set -eu
from=/app/clients/node; mkdir -p /out; bun --version; uname -m
for x in baileys-7.4.0:baileys/lib/index.js zapo:zapo-js/dist/esm/index.js; do
  lib=${x%%:*}; path=${x#*:}; main=${path#*/}; d=$from/compile-$lib; mkdir -p "$d"
  cp $from/client.mjs $from/guard.cjs "$d/"
  sed "s#import(pathToFileURL(join(cfg.path, '$main')).href)#import('$from/libs/$lib/node_modules/$path')#" $from/libs.mjs > "$d/libs.mjs"
  [ "$(grep -c "import('$from/libs/$lib/" "$d/libs.mjs")" = 1 ]
  printf "import './guard.cjs'\nimport './client.mjs'\n" > "$d/entry.mjs"
  for kind in bundle:--no-aot aot:; do
    name=$lib.${kind%%:*}; began=$(date +%s)
    # shellcheck disable=SC2086
    (cd "$d" && bun compile ./entry.mjs ${kind#*:} --compile-exec-argv=--expose-gc --outfile "/out/$name") 2>&1 | tail -n 40
    [ -x "/out/$name" ]
    echo "$name: $(($(date +%s) - began)) s, $(($(stat -c %s "/out/$name") / 1048576)) MB"
    # the harness starts `RUNTIME --expose-gc -r guard.cjs client.mjs run.json`; the executable takes only the last of these
    printf '#!/bin/sh\nfor last; do :; done\nexec /app/bin/%s "$last"\n' "$name" > "/out/$name.sh"; chmod +x "/out/$name.sh"
  done
done
