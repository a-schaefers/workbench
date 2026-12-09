#!/usr/bin/env bash
# Installs a pinned release of Antigravity CLI (`agy`) for CI, verified by SHA-256 before
# extracting (#1982).
#
#   scripts/install-agy.sh                        installs the pinned 1.5.21 release
#   scripts/install-agy.sh newest                 installs the newest release via Google's manifest (SHA-512 verified)
#   scripts/install-agy.sh <version> <sha256>     installs that pinned version and hash
#   AGY_ARCHIVE=/path/to/cli_linux_x64.tar.gz     verifies and installs from a local tarball
#
# Installs into $AGY_DIR (default ~/.local/agy) and prints that directory on stdout for
# $GITHUB_PATH.
set -euo pipefail

AGY_VERSION="1.5.21-6662629461196800"
AGY_EXPECTED_SEMVER="1.5.21"
AGY_SHA256="45c992ac7a08475fe895a4fc7cbb865f62d8454027f2f5174a5902c4621b426b"
AGY_BASE="https://storage.googleapis.com/antigravity-public/antigravity-cli"

if [ $# -gt 2 ]; then
  echo "usage: install-agy.sh [newest | <version> <sha256>]" >&2
  exit 64
fi

case "$(uname -sm)" in
  "Linux x86_64") ;;
  *) echo "install-agy.sh: no Antigravity CLI asset for $(uname -sm) here" >&2; exit 1 ;;
esac

hash_algo=sha256
if [ $# -eq 1 ] && [ "$1" = "newest" ]; then
  expected_semver=$(curl -fsSL --retry 3 "${AGY_BASE}/latest" | tr -d '[:space:]')
  case "$expected_semver" in
    *[!0-9.]*|'') echo "install-agy.sh: unexpected latest version '$expected_semver'" >&2; exit 1 ;;
  esac
  manifest=$(curl -fsSL --retry 3 "${AGY_BASE}/${expected_semver}/manifest.json")
  read -r url sum < <(MANIFEST="$manifest" AGY_BASE="$AGY_BASE" python3 -c '
import json, os, re, sys
m = json.loads(os.environ["MANIFEST"])
p = m["platforms"]["linux-x64"]
url, sha = p["url"], p["sha512"]
if not url.startswith(os.environ["AGY_BASE"] + "/"):
    sys.exit("install-agy.sh: unexpected download url: " + url)
if not re.fullmatch(r"[0-9a-f]{128}", sha):
    sys.exit("install-agy.sh: unexpected sha512 in manifest")
print(url, sha)
')
  hash_algo=sha512
elif [ $# -ge 1 ]; then
  version=$1
  sum=${2:-}
  [ -n "$sum" ] || { echo "install-agy.sh: a pinned version needs its sha256" >&2; exit 64; }
  expected_semver=${version%%-*}
  url="${AGY_BASE}/${version}/linux-x64/cli_linux_x64.tar.gz"
else
  version=$AGY_VERSION
  sum=$AGY_SHA256
  expected_semver=$AGY_EXPECTED_SEMVER
  url="${AGY_BASE}/${version}/linux-x64/cli_linux_x64.tar.gz"
fi

dir=${AGY_DIR:-$HOME/.local/agy}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

archive="$tmp/cli_linux_x64.tar.gz"
if [ -n "${AGY_ARCHIVE:-}" ]; then
  cp "$AGY_ARCHIVE" "$archive"
else
  curl -fsSL --retry 3 -o "$archive" "$url"
fi

if [ "$hash_algo" = "sha512" ]; then
  if command -v sha512sum >/dev/null; then
    echo "$sum  $archive" | sha512sum -c --quiet -
  else
    echo "$sum  $archive" | shasum -a 512 -c --quiet -
  fi
elif command -v sha256sum >/dev/null; then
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
