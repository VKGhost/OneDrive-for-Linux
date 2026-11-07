"""
D-Bus Session Service (org.onedrive.LinuxClient) for KDE Dolphin Plugin & CLI IPC.
Exposes methods to query file/folder sync status, pin folders for Full Sync ('Always Keep on This Device'),
dehydrate folders ('Free Up Space'), add SharePoint cross-site links, and emits real-time signals
(StatusChanged + org.kde.KDirNotify.FilesChanged) so Dolphin refreshes folder overlay icons immediately.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import DBUS_INTERFACE_NAME, DBUS_OBJECT_PATH, DBUS_SERVICE_NAME
from .sync_engine import SyncEngine

STATUS_TO_ICON_MAP: Dict[str, str] = {
    "pinned": "onedrive-status-pinned",
    "hydrated": "onedrive-status-hydrated",
    "synced": "onedrive-status-synced",
    "online-only": "onedrive-status-online-only",
    "syncing": "onedrive-status-syncing",
    "error": "onedrive-status-error",
    "paused": "onedrive-status-paused",
}


def get_overlays_for_status(status: str, is_sharepoint_link: bool = False) -> List[str]:
    overlays: List[str] = []
    icon = STATUS_TO_ICON_MAP.get(status)
    if icon:
        overlays.append(icon)
        if status in ("pinned", "hydrated", "synced", "online-only"):
            overlays.append("folder-cloud")
        elif status == "syncing":
            overlays.append("emblem-synchronized")
        elif status == "error":
            overlays.append("emblem-error")
    if is_sharepoint_link:
        overlays.append("onedrive-sharepoint-shortcut")
    return overlays


class OneDriveDBusBridge:
    """
    Provides D-Bus IPC methods and emits KDE KDirNotify / OverlayChanged signals
    whenever SyncEngine updates any file or folder's sync status.
    """

    def __init__(self, engine: SyncEngine):
        self.engine = engine
        self._dbus_lock = threading.RLock()
        self._last_kdirnotify_ts = 0.0
        self.engine.add_status_listener(self._on_engine_status_change)
        self._bus = None
        self._dbus_obj = None
        self._show_window_cb = None
        self._quit_app_cb = None

    def set_window_callbacks(self, show_cb=None, quit_cb=None) -> None:
        self._show_window_cb = show_cb
        self._quit_app_cb = quit_cb

    def show_window(self) -> bool:
        if self._show_window_cb is not None:
            try:
                self._show_window_cb()
                return True
            except Exception:
                pass
        return False

    def quit_app(self) -> bool:
        if self._quit_app_cb is not None:
            try:
                self._quit_app_cb()
                return True
            except Exception:
                pass
        return False

    def _resolve_path_and_account(self, full_or_rel_path: str) -> tuple[Optional[str], Optional[str]]:
        p = full_or_rel_path.strip()
        if p.startswith("file://"):
            p = p[7:]
        for sync_dir in self.engine.config.list_custom_sync_dirs():
            local_root = sync_dir.local_dir_path.rstrip("/")
            if p == local_root:
                return sync_dir.remote_rel_path, (sync_dir.account_id or None)
            if p.startswith(local_root + "/"):
                sub = p[len(local_root) :]
                base = sync_dir.remote_rel_path.rstrip("/")
                return (f"{base}{sub}" if base else sub), (sync_dir.account_id or None)
        for acct in self.engine.config.list_accounts():
            if not acct.mount_path:
                continue
            acct_mnt = acct.mount_path.rstrip("/")
            if p == acct_mnt:
                return "/", acct.account_id
            if p.startswith(acct_mnt + "/"):
                return p[len(acct_mnt) :], acct.account_id
        mount_str = str(self.engine.config.mount_path).rstrip("/")
        if p == mount_str:
            return "/", None
        if p.startswith(mount_str + "/"):
            return p[len(mount_str) :], None
        if p.startswith("/"):
            node = self.engine.get_node(p)
            if node is not None:
                return p, (node.account_id or None)
        return None, None

    def _to_rel_path(self, full_or_rel_path: str) -> Optional[str]:
        rel, _ = self._resolve_path_and_account(full_or_rel_path)
        return rel

    def _to_full_path(self, rel_path: str) -> str:
        mount_str = str(self.engine.config.mount_path).rstrip("/")
        if rel_path == "/" or not rel_path:
            return mount_str
        return f"{mount_str}/{rel_path.lstrip('/')}"

    def get_file_status(self, path_or_url: str) -> str:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return "untracked"
        return self.engine.get_status(rel, account_id=acct_id)

    def get_file_overlays(self, path_or_url: str) -> List[str]:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return []
        node = self.engine.get_node(rel, account_id=acct_id)
        if node is None:
            return []
        status = self.engine.get_status(rel, account_id=acct_id)
        return get_overlays_for_status(status, is_sharepoint_link=node.is_sharepoint_link)

    def pin_path(self, path_or_url: str) -> bool:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return False
        self.engine.set_folder_full_sync(rel, enabled=True, account_id=acct_id)
        return True

    def dehydrate_path(self, path_or_url: str) -> bool:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return False
        self.engine.set_folder_full_sync(rel, enabled=False, account_id=acct_id)
        return True

    def refresh_path(self, path_or_url: str) -> bool:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return False
        node = self.engine.get_node(rel, account_id=acct_id)
        if node and not node.is_folder:
            self.engine.ensure_hydrated(rel, account_id=acct_id)
        else:
            self.engine.sync_folder_metadata(rel, recursive=False, account_id=acct_id)
        return True

    def get_web_url(self, path_or_url: str) -> str:
        rel, acct_id = self._resolve_path_and_account(path_or_url)
        if rel is None:
            return ""
        node = self.engine.get_node(rel, account_id=acct_id)
        return node.web_url if node else ""

    def _on_engine_status_change(self, rel_path: str, status: str) -> None:
        if self._bus is None or status == "syncing":
            return
        full_path = self._to_full_path(rel_path)
        file_url = f"file://{full_path}"
        overlays = self.get_file_overlays(full_path)

        # Emit D-Bus signals safely under lock and throttle KDirNotify bursts
        with self._dbus_lock:
            try:
                import dbus

                bus = self._bus
                now = time.time()
                if now - self._last_kdirnotify_ts >= 0.25:
                    self._last_kdirnotify_ts = now
                    msg = dbus.lowlevel.SignalMessage("/", "org.kde.KDirNotify", "FilesChanged")
                    msg.append([dbus.String(file_url)], signature="as")
                    bus.send_message(msg)

                od_msg = dbus.lowlevel.SignalMessage(DBUS_OBJECT_PATH, DBUS_INTERFACE_NAME, "StatusChanged")
                od_msg.append(
                    dbus.String(full_path),
                    dbus.String(status),
                    [dbus.String(o) for o in overlays],
                    signature="ssas",
                )
                bus.send_message(od_msg)
            except Exception:
                pass

    def register_on_session_bus(self) -> bool:
        """Registers the org.onedrive.LinuxClient D-Bus service on the user's session bus."""
        try:
            import dbus
            import dbus.service

            bridge = self

            class DBusServiceObject(dbus.service.Object):
                def __init__(self, bus_name):
                    super().__init__(bus_name, DBUS_OBJECT_PATH)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="s")
                def GetFileStatus(self, path: str) -> str:
                    return bridge.get_file_status(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="as")
                def GetFileOverlays(self, path: str) -> list:
                    return bridge.get_file_overlays(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="b")
                def PinPath(self, path: str) -> bool:
                    return bridge.pin_path(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="b")
                def DehydratePath(self, path: str) -> bool:
                    return bridge.dehydrate_path(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="b")
                def RefreshPath(self, path: str) -> bool:
                    return bridge.refresh_path(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="s", out_signature="s")
                def GetWebUrl(self, path: str) -> str:
                    return bridge.get_web_url(path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="", out_signature="s")
                def GetMountPath(self) -> str:
                    return str(bridge.engine.config.mount_path)

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="", out_signature="b")
                def ShowWindow(self) -> bool:
                    return bridge.show_window()

                @dbus.service.method(DBUS_INTERFACE_NAME, in_signature="", out_signature="b")
                def Quit(self) -> bool:
                    return bridge.quit_app()

            self._bus = dbus.SessionBus()
            bus_name = dbus.service.BusName(DBUS_SERVICE_NAME, bus=self._bus)
            self._dbus_obj = DBusServiceObject(bus_name)
            return True
        except Exception:
            return False
