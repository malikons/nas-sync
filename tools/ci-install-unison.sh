#!/usr/bin/env bash
# CI only: put a static Unison build of the given version in DIR.  Usage: ci-install-unison.sh VERSION DIR
set -euo pipefail
ver=$1 dir=$2
# Each build CI may run, with its SHA-256: a replaced or altered download is refused before it runs
case "$ver" in
  2.52.1) asset="unison-v2.52.1+ocaml-4.10.2+x86_64.linux.static.tar.gz"
          sum=06e9403830ca99e17ff439745c083e00c3afa3b32dd403db96bc7c81162aba54 ;;
  2.53.8) asset="unison-2.53.8-ubuntu-22.04-x86_64-static.tar.gz"
          sum=bea4d8a8af15f8867ffe5de90b464b9438ae8190057eb8746c1d71e64be99d9e ;;
  2.54.0) asset="unison-2.54.0-ubuntu-22.04-x86_64-static.tar.gz"
          sum=d279dff18682c909d3ddb0b280ab151229b4798b9399b1d227084da424337d24 ;;
  *) echo "no pinned checksum for Unison $ver: add one here first" >&2; exit 1 ;;
esac
tmp=$(mktemp -d)
curl -fsSL --retry 3 -o "$tmp/u.tar.gz" "https://github.com/bcpierce00/unison/releases/download/v$ver/$asset"
echo "$sum  $tmp/u.tar.gz" | sha256sum -c --quiet -
tar -xzf "$tmp/u.tar.gz" -C "$tmp"
mkdir -p "$dir"
bin=$(find "$tmp" -type f -name unison -perm -u+x | head -1)
[ -n "$bin" ] || { echo "no unison binary in $asset" >&2; exit 1; }
cp "$bin" "$dir/unison"
"$dir/unison" -version
