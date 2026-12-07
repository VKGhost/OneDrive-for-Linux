#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BUILD_APP_DIR="$ROOT_DIR/build/flatpak-app"
REPO_DIR="$ROOT_DIR/build/flatpak-repo"
BUNDLE_PATH="$ROOT_DIR/onedrive-linux.flatpak"
APP_ID="org.onedrive.LinuxClient"

# 1. Extract assets from OneDriveSetup.exe
python3 "$ROOT_DIR/scripts/extract_exe_assets.py"

# 2. Compile FUSE3 C bridge with eager binding (-z,relro,-z,now)
gcc -shared -fPIC -O2 -Wl,-z,relro,-z,now $(pkg-config --cflags fuse3) \
    "$ROOT_DIR/src/fuse_helper/onedrive_fuse_bridge.c" \
    -o "$ROOT_DIR/src/onedrive_linux/libonedrive_fuse.so" \
    $(pkg-config --libs fuse3)

# 3. Compile KF6 Dolphin plugins and sync into bundled package plugins dir
cmake -B "$ROOT_DIR/src/dolphin_plugin/build" -S "$ROOT_DIR/src/dolphin_plugin" -GNinja -DCMAKE_BUILD_TYPE=Release
cmake --build "$ROOT_DIR/src/dolphin_plugin/build"
mkdir -p "$ROOT_DIR/src/onedrive_linux/plugins"
cp -f "$ROOT_DIR/src/dolphin_plugin/build/kf6/overlayicon/onedriveoverlayplugin.so" "$ROOT_DIR/src/onedrive_linux/plugins/"
cp -f "$ROOT_DIR/src/dolphin_plugin/build/kf6/kfileitemaction/onedriveitemactionplugin.so" "$ROOT_DIR/src/onedrive_linux/plugins/"
cp -f "$ROOT_DIR/src/dolphin_plugin/onedrive_servicemenu.desktop" "$ROOT_DIR/src/onedrive_linux/plugins/"

# 4. Initialize Flatpak build directory using installed org.kde.Platform//6.11
rm -rf "$BUILD_APP_DIR" "$REPO_DIR"
mkdir -p "$ROOT_DIR/build"

SDK_NAME="org.freedesktop.Sdk"
RUNTIME_NAME="org.freedesktop.Platform"
RUNTIME_BRANCH="25.08"

flatpak build-init "$BUILD_APP_DIR" "$APP_ID" "$SDK_NAME" "$RUNTIME_NAME" "$RUNTIME_BRANCH"
sed -i 's|runtime=org.freedesktop.Platform/x86_64/25.08|runtime=org.kde.Platform/x86_64/6.11|' "$BUILD_APP_DIR/metadata"

# 5. Populate /app inside the Flatpak build directory
FILES_DIR="$BUILD_APP_DIR/files"
mkdir -p \
    "$FILES_DIR/bin" \
    "$FILES_DIR/lib/python3/site-packages" \
    "$FILES_DIR/lib/qt6/plugins/kf6/overlayicon" \
    "$FILES_DIR/lib/qt6/plugins/kf6/kfileitemaction" \
    "$FILES_DIR/share/onedrive-linux/assets/icons" \
    "$FILES_DIR/share/onedrive-linux/scripts" \
    "$FILES_DIR/share/applications" \
    "$FILES_DIR/share/metainfo" \
    "$FILES_DIR/share/dbus-1/services" \
    "$FILES_DIR/share/kio/servicemenus" \
    "$FILES_DIR/share/icons/hicolor/scalable/apps" \
    "$FILES_DIR/share/icons/hicolor/scalable/emblems" \
    "$FILES_DIR/share/icons/hicolor/256x256/apps" \
    "$FILES_DIR/share/icons/hicolor/48x48/apps" \
    "$FILES_DIR/share/icons/hicolor/32x32/apps" \
    "$FILES_DIR/share/icons/hicolor/24x24/apps" \
    "$FILES_DIR/share/icons/hicolor/16x16/apps"

cp -r "$ROOT_DIR/src/onedrive_linux" "$FILES_DIR/lib/python3/site-packages/"
for pkg in requests urllib3 idna certifi charset_normalizer; do
    if [ -d "/usr/lib/python3.14/site-packages/$pkg" ]; then
        cp -r "/usr/lib/python3.14/site-packages/$pkg" "$FILES_DIR/lib/python3/site-packages/"
        find "$FILES_DIR/lib/python3/site-packages/$pkg" -name "*.so" -delete
    fi
done
# Strip all __pycache__ / .pyc bytecode so no local build paths (/home/<user>/...) are bundled into the Flatpak
find "$FILES_DIR/lib/python3/site-packages" -type d -name "__pycache__" -exec rm -rf {} +
find "$FILES_DIR/lib/python3/site-packages" -type f -name "*.py[co]" -delete
cp -f "$ROOT_DIR/src/dolphin_plugin/build/kf6/overlayicon/onedriveoverlayplugin.so" "$FILES_DIR/lib/qt6/plugins/kf6/overlayicon/"
cp -f "$ROOT_DIR/src/dolphin_plugin/build/kf6/kfileitemaction/onedriveitemactionplugin.so" "$FILES_DIR/lib/qt6/plugins/kf6/kfileitemaction/"
cp -r "$ROOT_DIR/assets/icons/"* "$FILES_DIR/share/onedrive-linux/assets/icons/"
cp -f "$ROOT_DIR/scripts/install_dolphin_plugin.sh" "$FILES_DIR/share/onedrive-linux/scripts/"
cp -f "$ROOT_DIR/scripts/unmount_onedrive_fuse.sh" "$FILES_DIR/share/onedrive-linux/scripts/"
chmod +x "$FILES_DIR/share/onedrive-linux/scripts/"*.sh
install -Dm755 "$ROOT_DIR/scripts/onedrive-linux-launcher.sh" "$FILES_DIR/bin/onedrive-linux"

install -Dm644 "$ROOT_DIR/flatpak/org.onedrive.LinuxClient.desktop" "$FILES_DIR/share/applications/$APP_ID.desktop"
install -Dm644 "$ROOT_DIR/flatpak/org.onedrive.LinuxClient.metainfo.xml" "$FILES_DIR/share/metainfo/$APP_ID.metainfo.xml"
install -Dm644 "$ROOT_DIR/src/dolphin_plugin/onedrive_servicemenu.desktop" "$FILES_DIR/share/kio/servicemenus/onedrive_servicemenu.desktop"

for svg in "$ROOT_DIR/assets/icons/"*.svg; do
    [ -f "$svg" ] || continue
    base_name="$(basename "$svg")"
    if [[ "$base_name" == org.onedrive.LinuxClient* ]]; then
        cp -f "$svg" "$FILES_DIR/share/icons/hicolor/scalable/apps/$base_name"
    else
        # Prefix with Flatpak App ID so Flatpak automatically exports emblems to the host
        prefixed="${APP_ID}.${base_name}"
        cp -f "$svg" "$FILES_DIR/share/icons/hicolor/scalable/emblems/$prefixed"
    fi
done
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-256.png" "$FILES_DIR/share/icons/hicolor/256x256/apps/$APP_ID.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-48.png" "$FILES_DIR/share/icons/hicolor/48x48/apps/$APP_ID.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-32.png" "$FILES_DIR/share/icons/hicolor/32x32/apps/$APP_ID.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-24.png" "$FILES_DIR/share/icons/hicolor/24x24/apps/$APP_ID.png"
cp -f "$ROOT_DIR/assets/icons/org.onedrive.LinuxClient-16.png" "$FILES_DIR/share/icons/hicolor/16x16/apps/$APP_ID.png"

# 6. Finish Flatpak build with required permissions (FUSE device, home filesystem, D-Bus, network)
flatpak build-finish "$BUILD_APP_DIR" \
    --command=onedrive-linux \
    --share=ipc \
    --share=network \
    --socket=fallback-x11 \
    --socket=wayland \
    --socket=session-bus \
    --device=all \
    --filesystem=home \
    --talk-name=org.freedesktop.Notifications \
    --talk-name=org.freedesktop.Flatpak \
    --talk-name=org.kde.StatusNotifierWatcher \
    --talk-name=org.kde.KDirNotify \
    --own-name=org.onedrive.LinuxClient

# 7. Export to OSTree repo and build single-file .flatpak bundle
flatpak build-export "$REPO_DIR" "$BUILD_APP_DIR" stable
flatpak build-bundle "$REPO_DIR" "$BUNDLE_PATH" "$APP_ID" stable

echo "Successfully built Flatpak bundle: $BUNDLE_PATH"
ls -lh "$BUNDLE_PATH"
