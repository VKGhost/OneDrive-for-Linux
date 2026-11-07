#!/usr/bin/env python3
"""
CLI & Desktop Entrypoint for OneDrive for Linux (Flatpak Edition).
"""

from __future__ import annotations

import argparse
import atexit
import fcntl
import json
import os
import signal
import sys
from pathlib import Path

from . import CANONICAL_ENTRA_APP_NAME, DBUS_INTERFACE_NAME, DBUS_OBJECT_PATH, DBUS_SERVICE_NAME, __version__
from .config import DEFAULT_PERSONAL_CLIENT_ID, ConfigManager, CustomSyncDirConfig
from .dbus_service import OneDriveDBusBridge
from .dolphin_installer import (
    ensure_logout_reboot_unmount_task_installed,
    get_dolphin_status_report,
    install_dolphin_plugins,
)
from .fuse_fs import OneDriveFuseFS, unmount_all_onedrive_fuse
from .graph_client import GraphClient
from .sync_engine import SyncEngine


_SINGLE_INSTANCE_LOCK_FD: int | None = None


def _acquire_single_gui_instance_or_activate_existing(config: ConfigManager) -> bool:
    """
    Ensures only 1 OneDrive GUI instance (and 1 cloud icon in the system tray) runs at a time.
    If an instance is already running, activates its window via D-Bus / SIGUSR1 and returns False.
    """
    global _SINGLE_INSTANCE_LOCK_FD
    lock_path = config.cache_dir / "gui_instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Another GUI instance already holds the lock -> activate its window
        existing_pid = None
        try:
            raw_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
            if raw_pid.isdigit():
                existing_pid = int(raw_pid)
        except Exception:
            pass
        os.close(fd)
        try:
            import dbus

            bus = dbus.SessionBus()
            proxy = bus.get_object(DBUS_SERVICE_NAME, DBUS_OBJECT_PATH)
            iface = dbus.Interface(proxy, dbus_interface=DBUS_INTERFACE_NAME)
            iface.ShowWindow()
        except Exception:
            pass
        if existing_pid:
            try:
                os.kill(existing_pid, signal.SIGUSR1)
            except Exception:
                pass
        return False

    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
    _SINGLE_INSTANCE_LOCK_FD = fd
    return True


def prompt_entra_app_cli(tenant_domain: str, canonical_name: str) -> tuple[bool, str | None]:
    print(f"\n=== Entra ID Application Required for Organization '{tenant_domain}' ===")
    print(f"Canonical Application Name (1 per org): {canonical_name}")
    print("1) Auto-create / reuse via Microsoft Graph API")
    print("2) Enter an existing Application (Client) ID for this organization")
    choice = input("Select [1/2] (default 1): ").strip() or "1"
    if choice == "2":
        cid = input(f"Enter Client ID for '{canonical_name}': ").strip()
        return (False, cid)
    return (True, None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="onedrive-linux",
        description=f"OneDrive for Linux v{__version__} (On-Demand FUSE, Full Folder Sync, SharePoint Links, Custom Sync Dirs, Dolphin Plugin)",
    )
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("gui", help="Launch the PySide6 Desktop GUI and System Tray")

    p_mount = sub.add_parser("mount", help="Mount OneDrive FUSE virtual filesystem in the foreground")
    p_mount.add_argument("--mountpoint", type=str, default=None)

    sub.add_parser("unmount", help="Gracefully unmount all OneDrive FUSE virtual filesystems")

    p_status = sub.add_parser("status", help="Show sync status and overlays for a file or folder")
    p_status.add_argument("path", type=str)

    p_pin = sub.add_parser("pin", help="Mark a folder or file for Full Sync ('Always Keep on This Device')")
    p_pin.add_argument("path", type=str)

    p_dehydrate = sub.add_parser("dehydrate", help="Convert a folder or file to On-Demand Online-Only ('Free Up Space')")
    p_dehydrate.add_argument("path", type=str)

    p_refresh = sub.add_parser("refresh", help="Force refresh metadata or file content from Graph")
    p_refresh.add_argument("path", type=str, default="/", nargs="?")

    p_sp = sub.add_parser("add-sharepoint-link", help="Mount an embedded SharePoint link pointing to another site")
    p_sp.add_argument("url", type=str, help="SharePoint folder or document library URL")
    p_sp.add_argument("--mount-path", type=str, default=None, help="Virtual path inside OneDrive (e.g. /PartnerDocs)")
    p_sp.add_argument("--full-sync", action="store_true", help="Fully sync all files in the linked SharePoint folder")

    sub.add_parser("discover-sharepoint-shortcuts", help="Auto-find all SharePoint shortcuts inside OneDrive")

    p_cdir = sub.add_parser("add-custom-sync-dir", help="Map any OneDrive/SharePoint folder to a custom local directory")
    p_cdir.add_argument("remote_path", type=str, help="Remote path in OneDrive/SharePoint (e.g. '/Accounting SharePoint')")
    p_cdir.add_argument("local_dir", type=str, help="Target local directory path on disk")
    p_cdir.add_argument(
        "--sync-mode",
        type=str,
        default="on_demand",
        choices=["on_demand", "on_demand_fuse", "full_sync"],
        help="Sync mode: 'on_demand' (default, virtual FUSE hydrate-on-open) or 'full_sync' (download all files)",
    )

    p_cmode = sub.add_parser("set-custom-dir-mode", help="Switch a custom directory between on_demand and full_sync")
    p_cmode.add_argument("local_dir", type=str, help="Local directory path")
    p_cmode.add_argument("sync_mode", type=str, choices=["on_demand", "on_demand_fuse", "full_sync"])

    sub.add_parser("sync-custom-dirs", help="Synchronize all configured custom local directories")

    sub.add_parser("list-accounts", help="List all signed-in Personal and Business accounts")
    p_switch = sub.add_parser("switch-account", help="Switch the active OneDrive account (Personal or Business)")
    p_switch.add_argument("account_id", type=str, help="Account ID to set active")

    sub.add_parser("signin-personal", help="Sign in with a Personal Microsoft account")

    p_biz = sub.add_parser(
        "signin-business",
        help=f"Sign in with a Business account (ensuring single per-org Entra App '{CANONICAL_ENTRA_APP_NAME}')",
    )
    p_biz.add_argument("--email", type=str, required=True, help="Work or school email (e.g. alice@contoso.com)")
    p_biz.add_argument("--client-id", type=str, default=None, help="Optional existing Client ID for the org")
    p_biz.add_argument("--admin-token", type=str, default=None, help="Optional Graph Admin token for auto-provisioning")

    sub.add_parser("install-dolphin-plugin", help="Install the KF6 Dolphin overlay & context-menu plugins")
    sub.add_parser("show-config", help="Print the current configuration file path and contents")

    args = parser.parse_args(argv)
    cmd = args.cmd or "gui"

    config = ConfigManager()
    graph = GraphClient(config=config)
    engine = SyncEngine(config=config, graph=graph)
    dbus_bridge = OneDriveDBusBridge(engine=engine)
    fuse_fs = OneDriveFuseFS(sync_engine=engine)

    if cmd == "show-config":
        print(f"Config Path: {config.config_path}")
        print(json.dumps(config.data, indent=2))
        return 0

    if cmd == "list-accounts":
        active = config.get_active_account()
        active_id = active.account_id if active else ""
        for acct in config.list_accounts():
            marker = "* ACTIVE" if acct.account_id == active_id else "  READY "
            print(f"{marker} | {acct.account_id} | {acct.account_type} | {acct.email} | Drive: {acct.drive_id}")
        return 0

    if cmd == "switch-account":
        engine.switch_active_account(args.account_id, sync_root=True)
        print(f"Switched active account to: {args.account_id}")
        return 0

    if cmd == "status":
        status = dbus_bridge.get_file_status(args.path)
        overlays = dbus_bridge.get_file_overlays(args.path)
        print(json.dumps({"path": args.path, "status": status, "overlays": overlays}, indent=2))
        return 0

    if cmd == "pin":
        ok = dbus_bridge.pin_path(args.path) or engine.set_folder_full_sync(args.path, enabled=True) is None
        print(f"Pinned for Full Sync ('Always Keep on This Device'): {args.path} -> {ok}")
        return 0

    if cmd == "dehydrate":
        ok = dbus_bridge.dehydrate_path(args.path) or engine.set_folder_full_sync(args.path, enabled=False) is None
        print(f"Dehydrated to On-Demand Online-Only ('Free Up Space'): {args.path} -> {ok}")
        return 0

    if cmd == "refresh":
        dbus_bridge.refresh_path(args.path)
        print(f"Refreshed: {args.path}")
        return 0

    if cmd == "add-sharepoint-link":
        sp_cfg = engine.sp_manager.register_sharepoint_url_link(
            sharepoint_url=args.url,
            mount_relative_path=args.mount_path,
            full_sync=args.full_sync,
        )
        print(f"Registered SharePoint link '{sp_cfg.name}' at {sp_cfg.relative_path} (Drive: {sp_cfg.drive_id})")
        return 0

    if cmd == "discover-sharepoint-shortcuts":
        links = engine.auto_discover_sharepoint_shortcuts(index_children=True)
        print(f"Auto-discovered {len(links)} SharePoint shortcut(s):")
        for l in links:
            print(f"  - {l.name}: {l.relative_path} -> Drive {l.drive_id} ({l.web_url})")
        return 0

    if cmd == "add-custom-sync-dir":
        acct = config.get_active_account()
        node = engine.get_node(args.remote_path)
        local_abs = os.path.abspath(os.path.expanduser(args.local_dir))
        sync_cfg = CustomSyncDirConfig(
            name=Path(local_abs).name or Path(args.remote_path).name or "CustomSync",
            remote_rel_path=ConfigManager._norm_rel(args.remote_path),
            local_dir_path=local_abs,
            account_id=acct.account_id if acct else "",
            drive_id=node.drive_id if node else "",
            item_id=node.item_id if node else "root",
            sync_mode=args.sync_mode,
            enabled=True,
        )
        config.add_custom_sync_dir(sync_cfg)
        cnt = engine.sync_custom_directory(sync_cfg)
        print(
            f"Mapped & synced '{sync_cfg.remote_rel_path}' <-> '{sync_cfg.local_dir_path}' "
            f"[mode={sync_cfg.sync_mode}] ({cnt} items)"
        )
        return 0

    if cmd == "set-custom-dir-mode":
        updated = config.set_custom_sync_dir_mode(args.local_dir, args.sync_mode)
        if not updated:
            print(f"Custom directory not found: {args.local_dir}", file=sys.stderr)
            return 1
        cnt = engine.sync_custom_directory(updated)
        print(f"Switched '{updated.local_dir_path}' to mode='{updated.sync_mode}' ({cnt} items)")
        return 0

    if cmd == "sync-custom-dirs":
        res = engine.sync_all_custom_directories()
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "signin-personal":
        acct = graph.auth.interactive_browser_sign_in(
            account_type="personal",
            client_id=DEFAULT_PERSONAL_CLIENT_ID,
            tenant="consumers",
            tenant_domain="consumers",
        )
        print(f"Signed in as {acct.display_name} ({acct.email}). Saved to {config.config_path}")
        return 0

    if cmd == "signin-business":
        tenant_id, tenant_domain = graph.auth.discover_tenant_id(args.email)
        graph.auth.last_bootstrap_tokens = None
        org_app = graph.auth.ensure_single_org_entra_app(
            tenant_id=tenant_id,
            tenant_domain=tenant_domain,
            admin_access_token=args.admin_token,
            prompt_create_callback=(
                (lambda _td, _name: (False, args.client_id)) if args.client_id else prompt_entra_app_cli
            ),
            login_hint=args.email if "@" in args.email else None,
        )
        print(f"Configured Organization Entra App '{org_app.app_name}' (App ID: {org_app.app_id}) in {config.config_path}")
        acct = graph.auth.interactive_browser_sign_in(
            account_type="business",
            client_id=org_app.app_id,
            tenant=org_app.tenant_id or "organizations",
            tenant_domain=org_app.tenant_domain,
            login_hint=args.email,
        )
        print(f"Signed in as {acct.display_name} ({acct.email}).")
        return 0

    if cmd == "install-dolphin-plugin":
        info = install_dolphin_plugins()
        print(get_dolphin_status_report())
        return 0 if (info.get("overlay_installed") and info.get("action_installed")) else 1

    if cmd == "unmount":
        unmounted = unmount_all_onedrive_fuse(config)
        print(f"Gracefully unmounted OneDrive FUSE mounts: {unmounted}")
        return 0

    if cmd == "mount":
        if args.mountpoint:
            fuse_fs.mountpoint = Path(os.path.abspath(os.path.expanduser(args.mountpoint)))
        ensure_logout_reboot_unmount_task_installed()
        dbus_bridge.register_on_session_bus()

        def _on_mount_sig(_signum, _frame):
            unmount_all_onedrive_fuse(config)
            sys.exit(0)

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            try:
                signal.signal(sig, _on_mount_sig)
            except Exception:
                pass
        atexit.register(lambda: unmount_all_onedrive_fuse(config))
        print(f"Mounting OneDrive FUSE filesystem at {fuse_fs.mountpoint} ...")
        return fuse_fs.run_blocking(foreground=True)

    # Default: GUI mode (enforce single instance so only 1 cloud icon appears in system tray)
    if not _acquire_single_gui_instance_or_activate_existing(config):
        print("OneDrive for Linux is already running; brought existing window to front.")
        return 0

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from .gui import OneDriveMainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("OneDrive for Linux")
    app.setApplicationDisplayName("OneDrive for Linux")
    app.setDesktopFileName("org.onedrive.LinuxClient")
    dbus_bridge.register_on_session_bus()
    win = OneDriveMainWindow(config=config, engine=engine, fuse_fs=fuse_fs, dbus_bridge=dbus_bridge)

    app.aboutToQuit.connect(win.cleanup_and_unmount)
    app.commitDataRequest.connect(lambda _sm: win.cleanup_and_unmount())
    atexit.register(win.cleanup_and_unmount)

    def _handle_exit_signal(_signum, _frame):
        win.quit_application()

    def _handle_usr1_signal(_signum, _frame):
        win._signals.show_window_requested.emit()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        try:
            signal.signal(sig, _handle_exit_signal)
        except Exception:
            pass
    try:
        signal.signal(signal.SIGUSR1, _handle_usr1_signal)
    except Exception:
        pass

    # Periodic heartbeat timer so Python processes POSIX signals immediately while inside Qt's C++ event loop
    sig_timer = QTimer(win)
    sig_timer.setInterval(250)
    sig_timer.timeout.connect(lambda: None)
    sig_timer.start()

    win.show()
    rc = app.exec()
    win.cleanup_and_unmount()
    app.processEvents()
    return rc


if __name__ == "__main__":
    sys.exit(main())
