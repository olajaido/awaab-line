#!/usr/bin/env bash
# Export relay_core/ and the shared Terraform modules at a git tag for vendoring into another repo.
# Usage: scripts/export_vendored.sh v0.1.0 /path/to/other-repo
set -euo pipefail
tag="${1:?tag, for example v0.1.0}"
dest="${2:?destination repo root}"
root="$(git rev-parse --show-toplevel)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git -C "$root" archive "$tag" relay_core infra/modules/fargate-wss-service infra/modules/network \
  | tar -x -C "$tmp"
rm -rf "$dest/relay_core" "$dest/infra/modules/fargate-wss-service" "$dest/infra/modules/network"
mkdir -p "$dest/infra/modules"
cp -R "$tmp/relay_core" "$dest/relay_core"
cp -R "$tmp/infra/modules/fargate-wss-service" "$tmp/infra/modules/network" "$dest/infra/modules/"
printf '%s\n' "$tag" > "$dest/relay_core/VENDORED_FROM"
echo "Vendored awaab-line $tag into $dest"
