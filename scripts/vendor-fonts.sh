#!/usr/bin/env bash
# Refresh the dashboard's self-hosted fonts in smokemon/static/fonts/.
#
# The hub often runs on a LAN with no internet, and its Content-Security-Policy allows fonts
# from the hub only, so the faces are copied from the Fontsource npm packages (latin subset,
# woff2) instead of being linked from a font CDN:
#   Archivo (variable: weight 100-900, width 62-125%)  display type
#   IBM Plex Sans 400/600                                body text
#   IBM Plex Mono 400/600                                figures, labels, logs
# All three are SIL Open Font License 1.1; the licence texts are copied next to the files.
#
#   scripts/vendor-fonts.sh
#
# Needs npm (only to download the tarballs). smokemon/static/fonts/FONTS records versions and
# sha256 sums; tests/test_dashboard_modules.py checks them.
set -euo pipefail
cd "$(dirname "$0")/.."
ARCHIVO="${ARCHIVO:-5.3.1}"
PLEX_SANS="${PLEX_SANS:-5.3.1}"
PLEX_MONO="${PLEX_MONO:-5.3.2}"
OUT=smokemon/static/fonts
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

(cd "$WORK" && npm pack --silent "@fontsource-variable/archivo@$ARCHIVO" \
  "@fontsource/ibm-plex-sans@$PLEX_SANS" "@fontsource/ibm-plex-mono@$PLEX_MONO" >/dev/null)
for pkg in "fontsource-variable-archivo-$ARCHIVO" "fontsource-ibm-plex-sans-$PLEX_SANS" "fontsource-ibm-plex-mono-$PLEX_MONO"; do
  mkdir -p "$WORK/$pkg" && tar xzf "$WORK/$pkg.tgz" -C "$WORK/$pkg"
done

mkdir -p "$OUT"
cp "$WORK/fontsource-variable-archivo-$ARCHIVO/package/files/archivo-latin-wdth-normal.woff2" "$OUT/archivo.woff2"
for w in 400 600; do
  cp "$WORK/fontsource-ibm-plex-sans-$PLEX_SANS/package/files/ibm-plex-sans-latin-$w-normal.woff2" "$OUT/plex-sans-$w.woff2"
  cp "$WORK/fontsource-ibm-plex-mono-$PLEX_MONO/package/files/ibm-plex-mono-latin-$w-normal.woff2" "$OUT/plex-mono-$w.woff2"
done
cp "$WORK/fontsource-variable-archivo-$ARCHIVO/package/LICENSE" "$OUT/LICENSE-archivo"
cp "$WORK/fontsource-ibm-plex-sans-$PLEX_SANS/package/LICENSE" "$OUT/LICENSE-plex"

{
  echo "@fontsource-variable/archivo $ARCHIVO (OFL-1.1)"
  echo "@fontsource/ibm-plex-sans $PLEX_SANS (OFL-1.1)"
  echo "@fontsource/ibm-plex-mono $PLEX_MONO (OFL-1.1)"
  echo "Latin subset, woff2. Copied by scripts/vendor-fonts.sh. Do not edit by hand."
  echo
  (cd "$OUT" && sha256sum archivo.woff2 plex-sans-400.woff2 plex-sans-600.woff2 plex-mono-400.woff2 plex-mono-600.woff2)
} > "$OUT/FONTS"
cat "$OUT/FONTS"
