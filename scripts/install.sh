#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if [[ $# -gt 0 ]]; then
    case "$1" in
        --check)     exec python3 scripts/setup.py check ;;
        --doctor)    exec python3 scripts/setup.py doctor ;;
        --uninstall) exec python3 scripts/setup.py uninstall ;;
        *) echo 'Usage: bash scripts/install.sh [--check|--doctor|--uninstall]' >&2; exit 2 ;;
    esac
fi
python3 scripts/setup.py check
python3 -m venv .venv
.venv/bin/python -m pip --disable-pip-version-check install -r requirements.txt
npm ci --prefix runtime --include=optional --no-audit --no-fund
.venv/bin/python scripts/setup.py register
