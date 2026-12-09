#!/usr/bin/env bash
# Installs a pinned release of Antigravity CLI (`agy`) for CI, verified by SHA-256 before
# extracting (#1982).
#
#   scripts/install-agy.sh                        installs the pinned 1.5.21 release
#   scripts/install-agy.sh <version> <sha256>     installs that pinned version and hash
#   AGY_ARCHIVE=/path/to/cli_linux_x64.tar.gz     verifies and installs from a local tarball
#
# Installs into $AGY_DIR (default ~/.local/agy) and prints that directory on stdout for
# $GITHUB_PATH.
set -euo pipefail

AGY_VERSION="1.5.21-6662629461196800"
AGY_EXPECTED_SEMVER="1.5.21"
AGY_SHA256="45c992ac7a08475fe895a4fc7cbb865f62d8454027f2f5174a5902c4621b426b"

if [ $# -gt 2 ]; then
  echo "usage: install-agy.sh [<version> <sha256>]" >&2
  exit 64
fi

if [ $# -ge 1 ]; then
  version=$1
  sum=${2:-}
  [ -n "$sum" ] || { echo "install-agy.sh: a pinned version needs its sha256" >&2; exit 64; }
  expected_semver=${version%%-*}
else
  version=$AGY_VERSION
  sum=$AGY_SHA256
  expected_semver=$AGY_EXPECTED_SEMVER
fi

case "$(uname -sm)" in
  "Linux x86_64") ;;
  *) echo "install-agy.sh: no Antigravity CLI asset for $(uname -sm) here" >&2; exit 1 ;;
esac

dir=${AGY_DIR:-$HOME/.local/agy}
url="https://storage.googleapis.com/antigravity-public/antigravity-cli/${version}/linux-x64/cli_linux_x64.tar.gz"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

archive="$tmp/cli_linux_x64.tar.gz"
if [ -n "${AGY_ARCHIVE:-}" ]; then
  cp "$AGY_ARCHIVE" "$archive"
else
  curl -fsSL --retry 3 -o "$archive" "$url"
fi

if command -v sha256sum >/dev/null; then
  echo "$sum  $archive" | sha256sum -c --quiet -
else
  echo "$sum  $archive" | shasum -a 256 -c --quiet -
fi

entry=$(tar tzf "$archive" | grep -E '(^|.*/)(agy|antigravity)$' | head -n 1 || true)
[ -n "$entry" ] || { echo "install-agy.sh: no agy binary found in archive" >&2; exit 1; }

mkdir -p "$tmp/unpack" "$dir"
tar xzf "$archive" -C "$tmp/unpack" "$entry"
mv "$tmp/unpack/$entry" "$dir/agy"
chmod +x "$dir/agy"

got=$(AGY_CLI_DISABLE_AUTO_UPDATE=true "$dir/agy" --version)
if [ "$got" != "$expected_semver" ]; then
  echo "install-agy.sh: expected agy --version '$expected_semver', got '$got'" >&2
  exit 1
fi

echo "$got" >&2
echo "$dir"
