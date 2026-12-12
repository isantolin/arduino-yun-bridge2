#!/usr/bin/env bash
# Install one CI APT package group declared in requirements/runtime.toml.
# Package inventories have a single source of truth; runners install only their group.
set -euo pipefail

group="${1:-}"
packages_output="$(python3 tools/audit/print_manifest_group.py apt "$group")"
if [ -z "$packages_output" ]; then
  echo "CI APT package group '$group' is empty." >&2
  exit 2
fi
mapfile -t packages <<< "$packages_output"

exec bash "$(dirname "$0")/apt_update_with_fallback.sh" "${packages[@]}"
