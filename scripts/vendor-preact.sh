#!/usr/bin/env bash
# Refresh the dashboard's vendored UI runtime: Preact, its hooks, and htm.
#
# The dashboard has no build step, so these are copied as-is from the published npm tarballs
# into smokemon/static/vendor/. The one change is the bare `from"preact"` import inside the
# hooks module, rewritten to the sibling file so a browser can resolve it without an import
# map. Source-map comments are dropped because the maps are not shipped.
#
#   scripts/vendor-preact.sh                 # versions pinned below
#   PREACT=10.29.1 HTM=3.1.1 scripts/vendor-preact.sh
#
# Needs npm (only to download the tarballs). Review the diff and the printed sha256 sums before
# committing; smokemon/static/vendor/VERSIONS records what is vendored.
set -euo pipefail
cd "$(dirname "$0")/.."
PREACT="${PREACT:-10.29.1}"
HTM="${HTM:-3.1.1}"
OUT=smokemon/static/vendor
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

(cd "$WORK" && npm pack --silent "preact@$PREACT" "htm@$HTM" >/dev/null)
mkdir -p "$WORK/preact" "$WORK/htm"
tar xzf "$WORK/preact-$PREACT.tgz" -C "$WORK/preact"
tar xzf "$WORK/htm-$HTM.tgz" -C "$WORK/htm"

strip_map() { sed -E '/^\/\/# sourceMappingURL=/d; s#//\# sourceMappingURL=[^ ]*$##'; }

mkdir -p "$OUT"
strip_map < "$WORK/preact/package/dist/preact.module.js" > "$OUT/preact.mjs"
strip_map < "$WORK/preact/package/hooks/dist/hooks.module.js" \
  | sed 's#from"preact"#from"./preact.mjs"#g' > "$OUT/hooks.mjs"
strip_map < "$WORK/htm/package/dist/htm.module.js" > "$OUT/htm.mjs"
cp "$WORK/preact/package/LICENSE" "$OUT/LICENSE-preact"
cp "$WORK/htm/package/LICENSE" "$OUT/LICENSE-htm"

grep -q 'from"preact"' "$OUT/hooks.mjs" && { echo "hooks.mjs still imports bare 'preact'" >&2; exit 1; }

{
  echo "preact $PREACT (MIT)  https://www.npmjs.com/package/preact"
  echo "htm $HTM (Apache-2.0)  https://www.npmjs.com/package/htm"
  echo "Copied by scripts/vendor-preact.sh. Do not edit by hand."
  echo
  (cd "$OUT" && sha256sum preact.mjs hooks.mjs htm.mjs)
} > "$OUT/VERSIONS"
cat "$OUT/VERSIONS"
