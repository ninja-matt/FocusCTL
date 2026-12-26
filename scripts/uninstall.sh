#!/usr/bin/env bash
set -euo pipefail

# Exact rollback / uninstall procedure for ofctl
# Usage:
#   uninstall.sh              Remove launcher + releases (preserves journal.sqlite & audit.jsonl)
#   uninstall.sh --rollback   Restore the explicitly verified stable release
#   uninstall.sh --purge-state Remove launcher, releases, and all journal/audit state

[[ $# -le 1 ]] || exit 2
case "${1:---uninstall}" in
  --uninstall|--rollback|--purge-state)
    exec "${OFCTL_PYTHON:-/opt/homebrew/bin/python3.13}" -I -B "$(dirname "$0")/release.py" "${1:---uninstall}" ;;
  *) exit 2 ;;
esac
