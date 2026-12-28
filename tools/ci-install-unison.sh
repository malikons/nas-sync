#!/usr/bin/env bash
# CI only: put a static Unison build of the given version in DIR.  Usage: ci-install-unison.sh VERSION DIR
set -euo pipefail
ver=$1 dir=$2
case "$ver" in
  2.52.*) asset="unison-v$ver+ocaml-4.10.2+x86_64.linux.static.tar.gz" ;;
  2.53.[0-7]) asset="unison-$ver-ubuntu-x86_64-static.tar.gz" ;;
  *) asset="unison-$ver-ubuntu-22.04-x86_64-static.tar.gz" ;;
esac
tmp=$(mktemp -d)
curl -fsSL --retry 3 -o "$tmp/u.tar.gz" "https://github.com/bcpierce00/unison/releases/download/v$ver/$asset"
tar -xzf "$tmp/u.tar.gz" -C "$tmp"
mkdir -p "$dir"
bin=$(find "$tmp" -type f -name unison -perm -u+x | head -1)
[ -n "$bin" ] || { echo "no unison binary in $asset" >&2; exit 1; }
cp "$bin" "$dir/unison"
"$dir/unison" -version
