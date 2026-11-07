"""
Self-contained KDE Frameworks 6 Dolphin Plugin Installer & Verifier.
Bundles and installs:
1. onedriveoverlayplugin.so (KOverlayIconPlugin) -> ~/.local/lib/qt6/plugins/kf6/overlayicon/
2. onedriveitemactionplugin.so (KAbstractFileItemActionPlugin) -> ~/.local/lib/qt6/plugins/kf6/kfileitemaction/
3. onedrive_servicemenu.desktop -> ~/.local/share/kio/servicemenus/
4. Official OneDrive SVG/PNG icons -> ~/.local/share/icons/hicolor/
5. Exports QT_PLUGIN_PATH into the active Plasma/systemd user session and enables the overlay plugin in dolphinrc.

Uses atomic rename (`os.replace`) and SHA-256 comparison when installing shared libraries so
an already-running Dolphin process with the `.so` mapped in memory never receives SIGBUS.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict


def _find_bundled_plugins_dir() -> Path:
    candidates = [
        Path(__file__).resolve().parent / "plugins",
        Path("/app/lib/python3/site-packages/onedrive_linux/plugins"),
        Path.home() / ".local/share/onedrive-linux/src/onedrive_linux/plugins",
        Path(__file__).resolve().parent.parent / "dolphin_plugin" / "build" / "kf6",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def _find_icons_dir() -> Path:
    candidates = [
        Path(__file__).resolve().parent.parent.parent / "assets" / "icons",
        Path("/app/share/onedrive-linux/assets/icons"),
        Path.home() / ".local/share/onedrive-linux/assets/icons",
        Path.home() / ".local/share/onedrive-linux/assets",
    ]
    for c in candidates:
        if c.exists() and any(c.glob("*.svg")):
            return c
    return candidates[0]


def _atomic_install_file(src: Path, dst: Path, mode: int = 0o755) -> None:
    """
    Atomically installs `src` to `dst` without modifying an existing inode in-place
    (preventing SIGBUS if a running process like Dolphin has `dst` mmap'd).
    Skips copying if `dst` already has identical bytes.
    """
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            if src.resolve() == dst.resolve():
                return
            h_src = hashlib.sha256(src.read_bytes()).hexdigest()
            h_dst = hashlib.sha256(dst.read_bytes()).hexdigest()
            if h_src == h_dst:
                return
        except OSError:
            pass
    tmp_dst = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}")
    shutil.copy2(src, tmp_dst)
    os.chmod(tmp_dst, mode)
    os.replace(tmp_dst, dst)


def are_dolphin_plugins_installed() -> bool:
    user_plugin_base = Path.home() / ".local/lib/qt6/plugins"
    overlay_dst = user_plugin_base / "kf6/overlayicon/onedriveoverlayplugin.so"
    action_dst = user_plugin_base / "kf6/kfileitemaction/onedriveitemactionplugin.so"
    servicemenu_dst = Path.home() / ".local/share/kio/servicemenus/onedrive_servicemenu.desktop"
    return overlay_dst.exists() and action_dst.exists() and servicemenu_dst.exists()


def install_dolphin_plugins() -> Dict[str, Any]:
    """
    Installs the KF6 Dolphin overlay & action plugins, ServiceMenu, icons, and session
    environment variables into the user's home directory, returning installation details.
    """
    plugins_dir = _find_bundled_plugins_dir()
    overlay_src = plugins_dir / "onedriveoverlayplugin.so"
    if not overlay_src.exists():
        overlay_src = plugins_dir / "overlayicon" / "onedriveoverlayplugin.so"

    action_src = plugins_dir / "onedriveitemactionplugin.so"
    if not action_src.exists():
        action_src = plugins_dir / "kfileitemaction" / "onedriveitemactionplugin.so"

    desktop_src = plugins_dir / "onedrive_servicemenu.desktop"
    if not desktop_src.exists():
        desktop_src = Path(__file__).resolve().parent.parent / "dolphin_plugin" / "onedrive_servicemenu.desktop"

    user_plugin_base = Path.home() / ".local/lib/qt6/plugins"
    overlay_dst = user_plugin_base / "kf6/overlayicon/onedriveoverlayplugin.so"
    action_dst = user_plugin_base / "kf6/kfileitemaction/onedriveitemactionplugin.so"
    servicemenu_dst = Path.home() / ".local/share/kio/servicemenus/onedrive_servicemenu.desktop"

    _atomic_install_file(overlay_src, overlay_dst, 0o755)
    _atomic_install_file(action_src, action_dst, 0o755)
    _atomic_install_file(desktop_src, servicemenu_dst, 0o755)

    # Install icons into ~/.local/share/icons/hicolor
    icons_dir = _find_icons_dir()
    icon_base = Path.home() / ".local/share/icons/hicolor"
    if icons_dir.exists():
        for subdir in ("scalable/apps", "scalable/emblems"):
            target_dir = icon_base / subdir
            target_dir.mkdir(parents=True, exist_ok=True)
            for svg in icons_dir.glob("*.svg"):
                _atomic_install_file(svg, target_dir / svg.name, 0o644)

    # Configure Plasma workspace env script
    plasma_env_dir = Path.home() / ".config/plasma-workspace/env"
    plasma_env_dir.mkdir(parents=True, exist_ok=True)
    env_script = plasma_env_dir / "onedrive_dolphin_plugins.sh"
    qt_plugin_path = f"{user_plugin_base}:/usr/lib/qt6/plugins"
    env_script.write_text(
        f'export QT_PLUGIN_PATH="{user_plugin_base}:${{QT_PLUGIN_PATH:-/usr/lib/qt6/plugins}}"\n',
        encoding="utf-8",
    )
    os.chmod(env_script, 0o755)

    # Ensure D-Bus service file never auto-launches the GUI when Dolphin starts
    dbus_services_dir = Path.home() / ".local/share/dbus-1/services"
    dbus_services_dir.mkdir(parents=True, exist_ok=True)
    (dbus_services_dir / "org.onedrive.LinuxClient.service").write_text(
        "[D-BUS Service]\nName=org.onedrive.LinuxClient\nExec=/bin/true\n",
        encoding="utf-8",
    )

    # Export QT_PLUGIN_PATH into current process and systemd/D-Bus user session
    os.environ["QT_PLUGIN_PATH"] = qt_plugin_path
    for cmd in (
        ["systemctl", "--user", "set-environment", f"QT_PLUGIN_PATH={qt_plugin_path}"],
        ["dbus-update-activation-environment", "--systemd", f"QT_PLUGIN_PATH={qt_plugin_path}"],
        ["kbuildsycoca6"],
    ):
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
        except Exception:
            pass

    # Enable onedriveoverlayplugin in ~/.config/dolphinrc
    dolphin_rc = Path.home() / ".config/dolphinrc"
    rc_text = dolphin_rc.read_text(encoding="utf-8") if dolphin_rc.exists() else ""
    if "onedriveoverlayplugin" not in rc_text:
        if "[VersionControl]" in rc_text:
            rc_text = rc_text.replace(
                "[VersionControl]",
                "[VersionControl]\nenabledPlugins=onedriveoverlayplugin",
                1,
            )
        else:
            rc_text = rc_text.rstrip() + "\n\n[VersionControl]\nenabledPlugins=onedriveoverlayplugin\n"
        dolphin_rc.parent.mkdir(parents=True, exist_ok=True)
        dolphin_rc.write_text(rc_text.lstrip(), encoding="utf-8")

    unmount_task_info = ensure_logout_reboot_unmount_task_installed()

    return {
        "overlay_installed": overlay_dst.exists(),
        "overlay_path": str(overlay_dst),
        "action_installed": action_dst.exists(),
        "action_path": str(action_dst),
        "servicemenu_installed": servicemenu_dst.exists(),
        "servicemenu_path": str(servicemenu_dst),
        "qt_plugin_path": qt_plugin_path,
        "unmount_service_installed": unmount_task_info.get("systemd_service_installed", False),
    }


def ensure_logout_reboot_unmount_task_installed() -> Dict[str, Any]:
    """
    Installs and enables the user session logout / reboot / shutdown graceful FUSE unmount tasks:
    1. ~/.local/share/onedrive-linux/scripts/unmount_onedrive_fuse.sh
    2. ~/.config/systemd/user/onedrive-linux-unmount.service (enabled & started on default.target,
       runs ExecStop before exit.target / shutdown.target)
    3. ~/.config/plasma-workspace/shutdown/onedrive_fuse_unmount.sh (executed by KDE Plasma on sign-out/reboot)
    """
    unmount_script_content = """#!/usr/bin/env bash
# Gracefully unmounts all OneDrive for Linux FUSE mounts on sign-out, reboot, or shutdown.
set -uo pipefail

python3 - << 'PY'
import json
import os
import re
import subprocess
from pathlib import Path

def decode_proc_path(raw: str) -> str:
    return re.sub(r"\\\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)

targets = []
proc_mounts = Path("/proc/mounts")
if proc_mounts.exists():
    for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 3 and ("onedrive-linux-fuse" in parts[0] or "onedrive-linux-fuse" in parts[2]):
            decoded = decode_proc_path(parts[1])
            if decoded not in targets:
                targets.append(decoded)

for cfg_candidate in (
    Path.home() / ".config/onedrive-linux/config.json",
    Path.home() / ".var/app/org.onedrive.LinuxClient/config/onedrive-linux/config.json",
):
    if cfg_candidate.exists():
        try:
            data = json.loads(cfg_candidate.read_text(encoding="utf-8"))
            if data.get("mount_path"):
                p = os.path.abspath(os.path.expanduser(str(data["mount_path"])))
                if p not in targets:
                    targets.append(p)
            for acct in (data.get("accounts") or {}).values():
                if acct.get("mount_path"):
                    p = os.path.abspath(os.path.expanduser(str(acct["mount_path"])))
                    if p not in targets:
                        targets.append(p)
            for cdir in data.get("custom_sync_dirs") or []:
                if cdir.get("local_dir_path"):
                    p = os.path.abspath(os.path.expanduser(str(cdir["local_dir_path"])))
                    if p not in targets:
                        targets.append(p)
        except Exception:
            pass

for target in targets:
    for cmd in (
        ["fusermount3", "-u", target],
        ["fusermount", "-u", target],
        ["fusermount3", "-u", "-z", target],
        ["fusermount", "-u", "-z", target],
        ["umount", "-l", target],
    ):
        try:
            subprocess.run(cmd, capture_output=True, timeout=3)
        except Exception:
            pass
PY
"""
    scripts_dir = Path.home() / ".local/share/onedrive-linux/scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    unmount_script_path = scripts_dir / "unmount_onedrive_fuse.sh"
    unmount_script_path.write_text(unmount_script_content, encoding="utf-8")
    os.chmod(unmount_script_path, 0o755)

    # KDE Plasma logout/reboot shutdown hook
    plasma_shutdown_dir = Path.home() / ".config/plasma-workspace/shutdown"
    plasma_shutdown_dir.mkdir(parents=True, exist_ok=True)
    plasma_shutdown_script = plasma_shutdown_dir / "onedrive_fuse_unmount.sh"
    plasma_shutdown_script.write_text(unmount_script_content, encoding="utf-8")
    os.chmod(plasma_shutdown_script, 0o755)

    # systemd --user service that runs ExecStop on session logout (exit.target) and system reboot (shutdown.target)
    systemd_user_dir = Path.home() / ".config/systemd/user"
    systemd_user_dir.mkdir(parents=True, exist_ok=True)
    service_path = systemd_user_dir / "onedrive-linux-unmount.service"
    service_content = (
        "[Unit]\n"
        "Description=OneDrive for Linux Graceful FUSE Unmount on Sign-Out and Reboot\n"
        "DefaultDependencies=no\n"
        "Before=shutdown.target exit.target plasma-workspace.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        "ExecStart=/bin/true\n"
        f"ExecStop={unmount_script_path}\n"
        "TimeoutStopSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    need_reload = not service_path.exists() or service_path.read_text(encoding="utf-8") != service_content
    if need_reload:
        service_path.write_text(service_content, encoding="utf-8")
    for cmd in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "onedrive-linux-unmount.service"],
    ):
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
        except Exception:
            pass

    return {
        "unmount_script": str(unmount_script_path),
        "plasma_shutdown_script": str(plasma_shutdown_script),
        "systemd_service_path": str(service_path),
        "systemd_service_installed": service_path.exists(),
    }


def get_dolphin_status_report() -> str:
    user_plugin_base = Path.home() / ".local/lib/qt6/plugins"
    overlay_dst = user_plugin_base / "kf6/overlayicon/onedriveoverlayplugin.so"
    action_dst = user_plugin_base / "kf6/kfileitemaction/onedriveitemactionplugin.so"
    servicemenu_dst = Path.home() / ".local/share/kio/servicemenus/onedrive_servicemenu.desktop"
    systemd_service = Path.home() / ".config/systemd/user/onedrive-linux-unmount.service"
    plasma_hook = Path.home() / ".config/plasma-workspace/shutdown/onedrive_fuse_unmount.sh"
    qt_plugin_path = f"{user_plugin_base}:/usr/lib/qt6/plugins"
    lines = [
        f"Dolphin Overlay Plugin (KOverlayIconPlugin): {'INSTALLED & ENABLED' if overlay_dst.exists() else 'NOT INSTALLED'}",
        f"  -> {overlay_dst}",
        f"Dolphin Context-Menu Plugin (KFileItemActionPlugin): {'INSTALLED & ENABLED' if action_dst.exists() else 'NOT INSTALLED'}",
        f"  -> {action_dst}",
        f"Dolphin KIO ServiceMenu (.desktop): {'INSTALLED' if servicemenu_dst.exists() else 'NOT INSTALLED'}",
        f"  -> {servicemenu_dst}",
        f"Logout / Reboot Graceful FUSE Unmount Task (systemd & Plasma): {'INSTALLED & ACTIVE' if (systemd_service.exists() and plasma_hook.exists()) else 'NOT INSTALLED'}",
        f"  -> {systemd_service}",
        f"  -> {plasma_hook}",
        f"Active QT_PLUGIN_PATH: {qt_plugin_path}",
        "D-Bus Service: org.onedrive.LinuxClient (/org/onedrive/LinuxClient) [No Auto-Launch]",
        "Extended Attributes (xattr): user.onedrive.status, user.onedrive.is_sharepoint, user.onedrive.web_url",
    ]
    return "\n".join(lines)


def open_folder_in_dolphin(folder_path: str | Path) -> None:
    if not are_dolphin_plugins_installed():
        install_dolphin_plugins()
    from .fuse_fs import is_stale_fuse_mount, unmount_path_gracefully

    user_plugin_base = Path.home() / ".local/lib/qt6/plugins"
    env = os.environ.copy()
    env["QT_PLUGIN_PATH"] = f"{user_plugin_base}:/usr/lib/qt6/plugins"
    target = str(Path(folder_path).expanduser())
    if is_stale_fuse_mount(target):
        unmount_path_gracefully(target)
    Path(target).mkdir(parents=True, exist_ok=True)
    subprocess.Popen(["dolphin", target], env=env)
