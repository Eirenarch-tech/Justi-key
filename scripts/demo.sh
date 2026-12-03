#!/usr/bin/env sh
# One-command JustiKey demo. Usage: scripts/demo.sh [--no-serve] [--port N] ...
# Needs Python 3.10+ and `pip install -r requirements.txt` (cryptography).
cd "$(dirname "$0")/.." || exit 1
if ! python3 -c "import cryptography" 2>/dev/null; then
    echo "Missing dependency. Run:  python3 -m pip install -r requirements.txt" >&2
    exit 1
fi
exec python3 scripts/demo.py "$@"
