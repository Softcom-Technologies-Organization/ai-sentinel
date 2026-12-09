#!/usr/bin/env bash
set -euo pipefail

case "${1:---dry-run}" in
  --dry-run) set -- --dry-run=full ;;
  --live) set -- ;;
  *) echo "Usage: RENOVATE_REPO=owner/repository $0 [--dry-run|--live]" >&2; exit 2 ;;
esac

REPO="${RENOVATE_REPO:?Set RENOVATE_REPO to the target owner/repository}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RENOVATE_TOKEN="${RENOVATE_TOKEN:-$(gh auth token --hostname github.com)}"
RENOVATE_CONFIG="$(cat "$SCRIPT_DIR/renovate.json")"

export RENOVATE_TOKEN RENOVATE_CONFIG
export LOG_LEVEL="${LOG_LEVEL:-info}"

docker run --rm -e RENOVATE_TOKEN -e RENOVATE_CONFIG -e LOG_LEVEL \
  renovate/renovate:45.24.7 --platform=github --onboarding=false \
  --require-config=ignored "$@" "$REPO"
