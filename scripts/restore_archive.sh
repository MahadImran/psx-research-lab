#!/usr/bin/env bash
set -euo pipefail

# PSX Research Lab — Offline Archive Restore Wrapper (M2-10)
# Reconstructs a local canonical SQLite database from a verified archive copy.
# Performs zero network / PSX / Cloudflare calls.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 --archive-dir <PATH> --db-path <SQLITE_PATH> [--date YYYY-MM-DD] [--schema-path <SQL>] [--report-out <JSON>]" >&2
  exit 2
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
exec "${PYTHON_BIN}" "${REPO_ROOT}/scripts/restore_archive.py" "$@"
