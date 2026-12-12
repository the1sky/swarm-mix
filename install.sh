#!/usr/bin/env bash
# Deploy only Swarm Mix, with version checks, backups and no global provider switch.
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
exec python3 -B "$SRC_DIR/install_hosts.py" "$@"
