#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [[ ! -d "../ARC2650" ]]; then
    printf '%s\n' "Place ARC2650 and ARC2650-romtool in the same parent directory." >&2
    exit 1
fi

arc2650_dir=$(cd -- "../ARC2650" && pwd -P)
venv_dir="$arc2650_dir/venv"
venv_python="$venv_dir/bin/python"
setup_stamp="$venv_dir/.arc2650-romtool-setup"

if [[ ! -f "$venv_dir/pyvenv.cfg" || ! -x "$venv_python" ]] || \
    ! "$venv_python" -c \
        'import sys
from importlib.metadata import version
if sys.version_info < (3, 14):
    raise SystemExit(1)
version("arc2650")
import arc2650' \
        >/dev/null 2>&1; then
    printf '%s\n' "ARC2650's shared virtual environment is not ready." \
        "Run ../ARC2650/run.sh once, close the ROM lobby, and retry." >&2
    exit 1
fi

dependency_fingerprint=$("$venv_python" -c 'import hashlib; from pathlib import Path; print(hashlib.sha256(Path("pyproject.toml").read_bytes()).hexdigest())')

dependencies_available() {
    PYGAME_HIDE_SUPPORT_PROMPT=1 "$venv_python" -c \
        'from importlib.metadata import version
version("arc2650-romtool")
version("pygame-ce")
import arc2650_romtool, pygame' \
        >/dev/null 2>&1
}

if [[ ! -f "$setup_stamp" ]] || [[ "$(cat "$setup_stamp")" != "$dependency_fingerprint" ]] || ! dependencies_available; then
    printf '%s\n' "Installing ARC2650-romtool in the shared ARC2650 virtual environment..."
    "$venv_python" -m pip install -e .
    if ! dependencies_available; then
        printf '%s\n' "ARC2650-romtool or pygame-ce could not be loaded." >&2
        exit 1
    fi
    printf '%s\n' "$dependency_fingerprint" > "$setup_stamp"
fi

exec "$venv_python" -m arc2650_romtool "$@"
