#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BUILD_DIR="$ROOT_DIR/src/dolphin_plugin/build"

# Ensure plugins are built
if [ ! -f "$BUILD_DIR/kf6/overlayicon/onedriveoverlayplugin.so" ]; then
    cmake -B "$BUILD_DIR" -S "$ROOT_DIR/src/dolphin_plugin" -GNinja -DCMAKE_BUILD_TYPE=Release
    cmake --build "$BUILD_DIR"
fi

# 1. Install KF6 Overlay & Context-Menu Plugins into ~/.local/lib/qt6/plugins/kf6
USER_PLUGIN_BASE="${HOME}/.local/lib/qt6/plugins/kf6"
mkdir -p "$USER_PLUGIN_BASE/overlayicon" "$USER_PLUGIN_BASE/kfileitemaction"
cp -f "$BUILD_DIR/kf6/overlayicon/onedriveoverlayplugin.so" "$USER_PLUGIN_BASE/overlayicon/"
cp -f "$BUILD_DIR/kf6/kfileitemaction/onedriveitemactionplugin.so" "$USER_PLUGIN_BASE/kfileitemaction/"

# 2. Configure KDE Plasma session environment so Dolphin loads ~/.local/lib/qt6/plugins
PLASMA_ENV_DIR="${HOME}/.config/plasma-workspace/env"
mkdir -p "$PLASMA_ENV_DIR"
cat > "$PLASMA_ENV_DIR/onedrive_dolphin_plugins.sh" << 'EOF'
export QT_PLUGIN_PATH="${HOME}/.local/lib/qt6/plugins:${QT_PLUGIN_PATH:-/usr/lib/qt6/plugins}"
EOF
chmod +x "$PLASMA_ENV_DIR/onedrive_dolphin_plugins.sh"

# 3. Install Dolphin KIO ServiceMenu (.desktop)
SERVICEMENU_DIR="${HOME}/.local/share/kio/servicemenus"
mkdir -p "$SERVICEMENU_DIR"
cp -f "$ROOT_DIR/src/dolphin_plugin/onedrive_servicemenu.desktop" "$SERVICEMENU_DIR/onedrive_servicemenu.desktop"
chmod +x "$SERVICEMENU_DIR/onedrive_servicemenu.desktop"

# 4. Install official extracted OneDrive SVG & PNG icons into ~/.local/share/icons/hicolor
ICON_BASE="${HOME}/.local/share/icons/hicolor"
mkdir -p "$ICON_BASE/scalable/apps" "$ICON_BASE/scalable/emblems" "$ICON_BASE/256x256/apps" "$ICON_BASE/48x48/apps" "$ICON_BASE/32x32/apps" "$ICON_BASE/24x24/apps" "$ICON_BASE/16x16/apps"

for svg in "$ROOT_DIR/assets/icons/"*.svg; do
    [ -f "$svg" ] || continue
    cp -f "$svg" "$ICON_BASE/scalable/apps/"
    cp -f "$svg" "$ICON_BASE/scalable/emblems/"
done

cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-256.png" "$ICON_BASE/256x256/apps/org.onedrive.LinuxClient.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-48.png" "$ICON_BASE/48x48/apps/org.onedrive.LinuxClient.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-32.png" "$ICON_BASE/32x32/apps/org.onedrive.LinuxClient.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-24.png" "$ICON_BASE/24x24/apps/org.onedrive.LinuxClient.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-16.png" "$ICON_BASE/16x16/apps/org.onedrive.LinuxClient.png"

# Enable OneDriveOverlayPlugin in Dolphin's rc config
DOLPHIN_RC="${HOME}/.config/dolphinrc"
if [ ! -f "$DOLPHIN_RC" ] || ! grep -q "onedriveoverlayplugin" "$DOLPHIN_RC" 2>/dev/null; then
    python3 - << 'PY'
import configparser
from pathlib import Path

rc = Path.home() / ".config" / "dolphinrc"
text = rc.read_text(encoding="utf-8") if rc.exists() else ""
if "[VersionControl]" not in text:
    text += "\n[VersionControl]\nenabledPlugins=onedriveoverlayplugin\n"
    rc.write_text(text.lstrip(), encoding="utf-8")
PY
fi

echo "Installed Dolphin KF6 plugins (onedriveoverlayplugin.so, onedriveitemactionplugin.so), ServiceMenu, and OneDrive icons."
