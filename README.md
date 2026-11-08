# OneDrive-for-Linux
Vibe Coded OneDrive Client for Linux using Google Antigravity

Native Linux OneDrive & SharePoint client built from the official `OneDriveSetup.exe` (v26.189.0928.0009) icon and asset bundle, packaged as a **Flatpak** (`org.onedrive.LinuxClient`) with **FUSE3 on-demand sync**, **full folder pinning**, **per-account isolated virtual filesystems**, **cross-site SharePoint links**, **Personal & Business sign-in with single-per-org Entra ID App provisioning**, and **KDE Frameworks 6 Dolphin plugins**.

## Maintenance & Forking Notice

- **Maintenance Status**: Active development and ongoing security updates will **not** be maintained on this application unless the author encounters personal issues while using the application.
- **Forking & Porting**: Other developers are welcome and encouraged to fork this project, build upon it, maintain their own versions, or port it to other Linux distributions, desktop environments, or platforms.

## Requirements

To run the package, the following dependencies are required:
- `python3`
- `python-pip` (`pip`)
- `PySide6` — **must be installed in the user directory** for the user running the program:
  ```bash
  pip install --user PySide6
  ```

## Key Features

1. **Extracted Official Assets (`scripts/extract_exe_assets.py`)**:
   - Extracts official OneDrive SVG/PNG icons, Files On-Demand badges (`online-only`, `hydrated`, `pinned`, `synced`, `syncing`, `error`, `sharepoint-shortcut`), and Nucleus auth metadata from `OneDriveSetup.exe`.
2. **On-Demand FUSE3 Virtual Filesystem & Graceful Unmount (`src/onedrive_linux/fuse_fs.py` + `src/fuse_helper/onedrive_fuse_bridge.c`)**:
   - Mounts OneDrive (and any custom directories) with all files visible immediately as `online-only` placeholders without consuming local disk space.
   - Transparently hydrates (downloads) files on-the-fly when opened (`open` / `read`) and uploads modified or newly created files on flush (`flush` / `release`).
   - Includes an out-of-process FUSE unmount watchdog and `systemd` / KDE Plasma logout & reboot hooks (`scripts/unmount_onedrive_fuse.sh`) so mounts are always gracefully liberated on app exit, Task Manager kill, sign-out, or reboot.
3. **Strict Per-Account `/` Isolation (Personal & Business Simultaneously)**:
   - Supports signing into both **Personal** (`consumers`) and **Business / Work or School** (`organizations`) accounts simultaneously.
   - Isolates each account's `/` root, metadata tree, SharePoint shortcuts, and target sync/mount folders (`OneDrive - Personal` vs. `OneDrive - <Organization>`).
4. **Full Folder Synchronization ("Always Keep on This Device")**:
   - Mark any folder or file for **Full Sync** via the GUI, CLI (`onedrive-linux pin <path>`), or Dolphin right-click context menu.
   - Recursively downloads and keeps all files in pinned folders synced offline, and supports **"Free Up Space"** (`onedrive-linux dehydrate <path>`) to revert folders back to on-demand placeholders.
5. **Embedded SharePoint Links Pointing to Other Sites (`src/onedrive_linux/sharepoint_links.py`)**:
   - Automatically detects and mounts Microsoft Graph `remoteItem` shortcuts ("Add shortcut to My files") pointing to other SharePoint sites.
   - Parses embedded `.url` / `.onedrive-link` / `.webloc` shortcut files inside OneDrive folders that point to `https://<tenant>.sharepoint.com/sites/<OtherSite>/...` and mounts the target SharePoint folder inline.
6. **Single-Per-Org Entra App Provisioning (`src/onedrive_linux/auth.py`)**:
   - Enforces a fixed canonical Entra Application name: **`OneDrive-Linux-Flatpak-Sync`**.
   - Queries the organization's Entra ID for an existing `OneDrive-Linux-Flatpak-Sync` app so **only 1 app per organization** is ever created, strictly scoped to user-delegated permissions (`User.Read`, `Files.ReadWrite`, `Files.ReadWrite.All`, `offline_access`).
7. **KDE Dolphin Plugin (`src/dolphin_plugin/`)**:
   - **`onedriveoverlayplugin.so` (`KOverlayIconPlugin`)**: Displays live sync status overlay badges + cloud emblem on files and folders in Dolphin using non-blocking FUSE `getxattr` and real-time `org.onedrive.LinuxClient.StatusChanged` / `org.kde.KDirNotify` D-Bus signals.
   - **`onedriveitemactionplugin.so` (`KAbstractFileItemActionPlugin`) + `onedrive_servicemenu.desktop`**: Adds a **OneDrive** right-click context menu in Dolphin to view sync status, toggle **Always Keep on This Device (Full Sync)**, **Free Up Space (On-Demand)**, **Refresh Now**, and **Copy SharePoint / OneDrive Web Link**.

## Quick Start

```bash
# Install the built Flatpak bundle
flatpak install --user -y ./onedrive-linux.flatpak

# Install the KDE Frameworks 6 Dolphin overlay & context-menu plugins + FUSE unmount hooks
./scripts/install_dolphin_plugin.sh

# Launch the Desktop GUI
./scripts/onedrive-linux-launcher.sh gui

# Or run CLI commands via Flatpak
flatpak run org.onedrive.LinuxClient show-config
flatpak run org.onedrive.LinuxClient signin-personal
flatpak run org.onedrive.LinuxClient signin-business --email user@organization.com
flatpak run org.onedrive.LinuxClient mount --mountpoint ~/OneDrive
```
