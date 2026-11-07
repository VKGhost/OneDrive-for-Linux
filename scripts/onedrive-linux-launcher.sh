#!/usr/bin/env bash
set -euo pipefail

if [ -f "/.flatpak-info" ]; then
    export PYTHONPATH="/app/lib/python3/site-packages:${PYTHONPATH:-}"
    CMD="${1:-gui}"
    if [ "$CMD" = "gui" ] && ! python3 -c "import PySide6" >/dev/null 2>&1; then
        # Sync bundled package & assets to ~/.local/share/onedrive-linux and run GUI via host PySide6
        HOST_RUNTIME_DIR="${HOME}/.local/share/onedrive-linux"
        mkdir -p "$HOST_RUNTIME_DIR/src" "$HOST_RUNTIME_DIR/assets" "$HOST_RUNTIME_DIR/scripts"
        cp -rf --remove-destination /app/lib/python3/site-packages/onedrive_linux "$HOST_RUNTIME_DIR/src/"
        cp -rf --remove-destination /app/share/onedrive-linux/assets/* "$HOST_RUNTIME_DIR/assets/" 2>/dev/null || true
        cp -rf --remove-destination /app/share/onedrive-linux/scripts/* "$HOST_RUNTIME_DIR/scripts/" 2>/dev/null || true
        exec flatpak-spawn --host \
            --env=PYTHONPATH="$HOST_RUNTIME_DIR/src" \
            /usr/bin/python3 -m onedrive_linux.cli "$@"
    fi
    exec python3 -m onedrive_linux.cli "$@"
else
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
    export PYTHONPATH="$ROOT_DIR/src:${PYTHONPATH:-}"
    exec python3 -m onedrive_linux.cli "$@"
fi
