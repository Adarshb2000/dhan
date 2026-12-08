#!/bin/sh
# Build the deploy bundle of a release:
#
#   scripts/make-deploy-bundle.sh <tag> <outdir>
#
# Writes <outdir>/paisa-deploy.tar.gz and <outdir>/paisa-deploy.tar.gz.sha256 (sha256sum
# format, file name only). The archive holds one top-level directory, paisa/, with the
# compose files, setup.sh, the proxy files, .env.example, a VERSION file with the tag and
# docs/selfhost/. Run it from anywhere; it reads the repository it lives in. Works with
# GNU tar and bsdtar (macOS).
set -eu

[ $# -eq 2 ] || { echo "usage: $0 <tag> <outdir>" >&2; exit 2; }
TAG=$1
OUT=$2
case $TAG in
  v[0-9]*) ;;
  *) echo "make-deploy-bundle.sh: the tag must look like v1.2.0, got: $TAG" >&2; exit 2 ;;
esac
case $TAG in
  *[!A-Za-z0-9._-]*) echo "make-deploy-bundle.sh: invalid tag: $TAG" >&2; exit 2 ;;
esac

ROOT=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/paisa/docs"

for f in docker-compose.yml docker-compose.gpu.yml setup.sh nginx-real-ip.sh Caddyfile .env.example; do
  [ -f "$ROOT/$f" ] || { echo "make-deploy-bundle.sh: missing $f" >&2; exit 1; }
  cp "$ROOT/$f" "$STAGE/paisa/$f"
done
cp -R "$ROOT/docs/selfhost" "$STAGE/paisa/docs/selfhost"
chmod 755 "$STAGE/paisa/setup.sh" "$STAGE/paisa/nginx-real-ip.sh"
printf '%s\n' "$TAG" > "$STAGE/paisa/VERSION"
# One fixed time for every entry, so the archive does not depend on when it was built.
find "$STAGE" -exec touch -t 202001010000 {} +

# macOS tar would add ._* AppleDouble entries for extended attributes.
COPYFILE_DISABLE=1
export COPYFILE_DISABLE

# Sorted entry list, then tar reads exactly that list. Owner/group are numeric 0 (no host
# user names); the flag differs between GNU tar and bsdtar.
(cd "$STAGE" && find paisa | LC_ALL=C sort) > "$STAGE/list"
if tar --version 2>/dev/null | grep -qi 'gnu tar'; then
  (cd "$STAGE" && tar --owner=0 --group=0 --numeric-owner --no-recursion -T list -cf - ) | gzip -n > "$OUT/paisa-deploy.tar.gz"
else
  (cd "$STAGE" && tar --uid 0 --gid 0 --uname '' --gname '' -n -T list -cf - ) | gzip -n > "$OUT/paisa-deploy.tar.gz"
fi

if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUT" && sha256sum paisa-deploy.tar.gz > paisa-deploy.tar.gz.sha256)
else
  (cd "$OUT" && shasum -a 256 paisa-deploy.tar.gz > paisa-deploy.tar.gz.sha256)
fi
echo "Wrote $OUT/paisa-deploy.tar.gz and .sha256 for $TAG"
