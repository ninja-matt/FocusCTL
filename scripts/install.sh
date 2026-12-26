#!/usr/bin/env bash
set -euo pipefail
[[ $# == 0 || ( $# == 2 && $1 == --mark-stable ) ]] || exit 2
exec "${OFCTL_PYTHON:-/opt/homebrew/bin/python3.13}" -I -B "$(dirname "$0")/release.py" "$@"
