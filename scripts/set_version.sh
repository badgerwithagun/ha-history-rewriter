#!/bin/bash
# Sets the version everywhere it's held, from a version or a release's tag: set_version.sh v0.2.0
set -euo pipefail
version=${1#v}
if ! [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "$1 isn't a version such as v0.2.0" >&2
  exit 1
fi
cd "$(dirname "$0")/.."
sed -i "s/^version = .*/version = \"$version\"/" pyproject.toml
sed -i "s/\"version\": .*/\"version\": \"$version\"/" custom_components/history_rewriter/manifest.json
