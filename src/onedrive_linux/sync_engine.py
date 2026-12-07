"""
OneDrive & SharePoint On-Demand Sync Engine.
Manages the virtual filesystem metadata index (SQLite), on-demand file hydration,
full folder pinning ('Always Keep on This Device'), dehydration ('Free Up Space'),
delta synchronization, and embedded SharePoint cross-site folders.
"""

from __future__ import annotations

import calendar
import errno
import os
import shutil
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import AccountConfig, ConfigManager, CustomSyncDirConfig, SharePointLinkConfig
from .graph_client import GraphClient
from .sharepoint_links import (
    SharePointLinkManager,
    extract_remote_item_shortcut,
    parse_internet_shortcut_url,
)


def is_transient_editor_file(name: str) -> bool:
    """
    Returns True for editor lock files, swap files, and atomic-save temporary files
    (LibreOffice .~lock.*# / *.tmp, MS Office ~$*, GIO .goutputstream-*, Vim .*.swp, etc.)
    that must remain local-only so SharePoint/OneDrive never rejects them with HTTP 400
    and atomic rename-over-target saves work smoothly.
    """
    if not name:
        return False
    lower = name.lower()
    if lower.startswith((".~lock.", "~$", ".goutputstream-", ".#", ".~")):
        return True
    if name.startswith("#") and name.endswith("#") and len(name) > 2:
        return True
    if lower.endswith((".tmp", ".temp", ".part", ".crdownload", ".swp", ".swo", ".swn", ".kate-swp", "~")):
        return True
    if lower in (".ds_store", "thumbs.db", "desktop.ini"):
        return True
    return False


def is_local_only_item_id(item_id: str) -> bool:
    return not item_id or item_id.startswith(("local-temp-", "staging-"))


def parse_iso_timestamp(ts: Optional[str]) -> float:
    if not ts:
        return time.time()
    try:
        cleaned = ts.rstrip("Z").split(".")[0]
        dt = datetime.strptime(cleaned, "%Y-%m-%dT%H:%M:%S")
        return float(calendar.timegm(dt.timetuple()))
    except Exception:
        return time.time()


@dataclass
class VFSNode:
    rel_path: str
    parent_path: str
    name: str
    is_folder: bool
    size: int
    mtime: float
    drive_id: str
    item_id: str
    site_id: str = ""
    is_sharepoint_link: bool = False
    web_url: str = ""
    sync_status: str = "online-only"  # online-only | hydrated | pinned | syncing | error
    local_blob_path: str = ""
    etag: str = ""
    account_id: str = ""


class SyncEngine:
    """
    Core synchronization engine backing the FUSE filesystem, GUI, and Dolphin plugin.
    """

    def __init__(
        self,
        config: ConfigManager,
        graph: Optional[GraphClient] = None,
        status_callback: Optional[Callable[[str, str], None]] = None,
    ):
        self.config = config
        self.graph = graph or GraphClient(config=config)
        self.sp_manager = SharePointLinkManager(config=config, graph=self.graph)
        self._lock = threading.RLock()
        self._status_callbacks: List[Callable[[str, str], None]] = []
        self._custom_fuse_mounts: Dict[str, Any] = {}
        self._pending_uploads: Dict[Tuple[str, str], Path] = {}
        self._retry_stop = threading.Event()
        self._retry_thread: Optional[threading.Thread] = None
        if status_callback:
            self._status_callbacks.append(status_callback)

        self.db_path = self.config.cache_dir / "metadata.sqlite"
        self.blobs_dir = self.config.cache_dir / "blobs"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def close(self) -> None:
        self._retry_stop.set()
        with self._lock:
            from .fuse_fs import unmount_all_onedrive_fuse

            for mnt in list(self._custom_fuse_mounts.values()):
                try:
                    mnt.unmount()
                except Exception:
                    pass
            self._custom_fuse_mounts.clear()
            try:
                unmount_all_onedrive_fuse(self.config)
            except Exception:
                pass
            if getattr(self, "_conn", None) is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _is_local_only_node(node: VFSNode) -> bool:
        return node.sync_status == "local-temp" or is_local_only_item_id(node.item_id)

    @staticmethod
    def _atomic_copy_file(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.resolve() == dst.resolve():
            return
        tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.copytmp")
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def _schedule_deferred_upload(self, acct_id: str, rel_path: str, blob_path: Path) -> None:
        norm = ConfigManager._norm_rel(rel_path)
        with self._lock:
            self._pending_uploads[(acct_id, norm)] = blob_path
            if self._retry_thread is None or not self._retry_thread.is_alive():
                self._retry_thread = threading.Thread(target=self._retry_upload_loop, daemon=True)
                self._retry_thread.start()

    def _retry_upload_loop(self) -> None:
        while not self._retry_stop.wait(5.0):
            with self._lock:
                items = list(self._pending_uploads.items())
            if not items:
                break
            for (acct_id, norm), blob_path in items:
                if self._retry_stop.is_set():
                    return
                if not blob_path.exists():
                    with self._lock:
                        self._pending_uploads.pop((acct_id, norm), None)
                    continue
                try:
                    self.create_or_update_local_file(
                        norm,
                        blob_path,
                        account_id=acct_id,
                        allow_deferred_retry=False,
                    )
                except Exception:
                    pass

    def add_status_listener(self, cb: Callable[[str, str], None]) -> None:
        with self._lock:
            self._status_callbacks.append(cb)

    def _notify_status(self, rel_path: str, status: str) -> None:
        norm = ConfigManager._norm_rel(rel_path)
        for cb in list(self._status_callbacks):
            try:
                cb(norm, status)
            except Exception:
                pass

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _resolve_account(self, account_id: Optional[str] = None) -> Optional[AccountConfig]:
        if account_id and account_id != "default":
            acct = self.config.get_account(account_id)
            if acct:
                return acct
        return self.config.get_active_account()

    def _resolve_account_id(self, account_id: Optional[str] = None) -> str:
        if account_id and account_id != "default":
            return account_id
        acct = self.config.get_active_account()
        return acct.account_id if acct and acct.account_id else "default"

    def _infer_node_account_id(self, drive_id: str, is_sharepoint_link: bool) -> str:
        for acct in self.config.list_accounts():
            if drive_id and acct.drive_id == drive_id:
                return acct.account_id
        for sp in self.config.list_sharepoint_links():
            if drive_id and sp.drive_id == drive_id and sp.account_id:
                return sp.account_id
        if is_sharepoint_link:
            for acct in self.config.list_accounts():
                if acct.account_type == "business":
                    return acct.account_id
        return self._resolve_account_id()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(vfs_nodes)").fetchall()]
            if cols and "account_id" not in cols:
                legacy_rows = conn.execute("SELECT * FROM vfs_nodes").fetchall()
                conn.execute("DROP TABLE vfs_nodes")
            else:
                legacy_rows = []

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vfs_nodes (
                    account_id TEXT NOT NULL DEFAULT 'default',
                    rel_path TEXT NOT NULL,
                    parent_path TEXT NOT NULL,
                    name TEXT NOT NULL,
                    is_folder INTEGER NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    mtime REAL NOT NULL,
                    drive_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    site_id TEXT NOT NULL DEFAULT '',
                    is_sharepoint_link INTEGER NOT NULL DEFAULT 0,
                    web_url TEXT NOT NULL DEFAULT '',
                    sync_status TEXT NOT NULL DEFAULT 'online-only',
                    local_blob_path TEXT NOT NULL DEFAULT '',
                    etag TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (account_id, rel_path)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_acct_parent ON vfs_nodes(account_id, parent_path)")

            for r in legacy_rows:
                if r["rel_path"] == "/":
                    continue
                inferred_acct = self._infer_node_account_id(r["drive_id"], bool(r["is_sharepoint_link"]))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO vfs_nodes (
                        account_id, rel_path, parent_path, name, is_folder, size, mtime,
                        drive_id, item_id, site_id, is_sharepoint_link, web_url,
                        sync_status, local_blob_path, etag
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inferred_acct,
                        r["rel_path"],
                        r["parent_path"],
                        r["name"],
                        r["is_folder"],
                        r["size"],
                        r["mtime"],
                        r["drive_id"],
                        r["item_id"],
                        r["site_id"],
                        r["is_sharepoint_link"],
                        r["web_url"],
                        r["sync_status"],
                        r["local_blob_path"],
                        r["etag"],
                    ),
                )

            # Ensure root node exists for all configured accounts as well as active/default
            accounts = self.config.list_accounts()
            if accounts:
                for acct in accounts:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO vfs_nodes
                        (account_id, rel_path, parent_path, name, is_folder, size, mtime, drive_id, item_id, sync_status)
                        VALUES (?, '/', '', '', 1, 4096, ?, ?, 'root', 'synced')
                        """,
                        (acct.account_id, time.time(), acct.drive_id or "default"),
                    )
            else:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO vfs_nodes
                    (account_id, rel_path, parent_path, name, is_folder, size, mtime, drive_id, item_id, sync_status)
                    VALUES ('default', '/', '', '', 1, 4096, ?, 'default', 'root', 'synced')
                    """,
                    (time.time(),),
                )
            conn.commit()

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> VFSNode:
        return VFSNode(
            rel_path=row["rel_path"],
            parent_path=row["parent_path"],
            name=row["name"],
            is_folder=bool(row["is_folder"]),
            size=int(row["size"]),
            mtime=float(row["mtime"]),
            drive_id=row["drive_id"],
            item_id=row["item_id"],
            site_id=row["site_id"],
            is_sharepoint_link=bool(row["is_sharepoint_link"]),
            web_url=row["web_url"],
            sync_status=row["sync_status"],
            local_blob_path=row["local_blob_path"],
            etag=row["etag"],
            account_id=row["account_id"] if "account_id" in row.keys() else "",
        )

    def upsert_node(self, node: VFSNode, account_id: Optional[str] = None) -> None:
        acct_id = account_id or node.account_id or self._resolve_account_id()
        node.account_id = acct_id
        with self._lock, self._connect() as conn:
            if acct_id != "default":
                # Clean up any un-scoped ('default') placeholder with the same rel_path
                conn.execute(
                    "DELETE FROM vfs_nodes WHERE account_id = 'default' AND rel_path = ?",
                    (node.rel_path,),
                )
            conn.execute(
                """
                INSERT INTO vfs_nodes (
                    account_id, rel_path, parent_path, name, is_folder, size, mtime,
                    drive_id, item_id, site_id, is_sharepoint_link, web_url,
                    sync_status, local_blob_path, etag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, rel_path) DO UPDATE SET
                    parent_path=excluded.parent_path,
                    name=excluded.name,
                    is_folder=excluded.is_folder,
                    size=excluded.size,
                    mtime=excluded.mtime,
                    drive_id=excluded.drive_id,
                    item_id=excluded.item_id,
                    site_id=excluded.site_id,
                    is_sharepoint_link=excluded.is_sharepoint_link,
                    web_url=excluded.web_url,
                    sync_status=excluded.sync_status,
                    local_blob_path=excluded.local_blob_path,
                    etag=excluded.etag
                """,
                (
                    acct_id,
                    node.rel_path,
                    node.parent_path,
                    node.name,
                    1 if node.is_folder else 0,
                    node.size,
                    node.mtime,
                    node.drive_id,
                    node.item_id,
                    node.site_id,
                    1 if node.is_sharepoint_link else 0,
                    node.web_url,
                    node.sync_status,
                    node.local_blob_path,
                    node.etag,
                ),
            )
            conn.commit()
        self._notify_status(node.rel_path, node.sync_status)

    def get_node(self, rel_path: str, account_id: Optional[str] = None) -> Optional[VFSNode]:
        norm = ConfigManager._norm_rel(rel_path)
        acct_id = self._resolve_account_id(account_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM vfs_nodes WHERE account_id = ? AND rel_path = ?",
                (acct_id, norm),
            ).fetchone()
            if not row and acct_id != "default":
                row = conn.execute(
                    "SELECT * FROM vfs_nodes WHERE account_id = 'default' AND rel_path = ?",
                    (norm,),
                ).fetchone()
            return self._row_to_node(row) if row else None

    def list_children(self, parent_rel_path: str, account_id: Optional[str] = None) -> List[VFSNode]:
        norm = ConfigManager._norm_rel(parent_rel_path)
        acct_id = self._resolve_account_id(account_id)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM vfs_nodes WHERE account_id = ? AND parent_path = ? ORDER BY is_folder DESC, name ASC",
                (acct_id, norm),
            ).fetchall()
            if not rows and acct_id != "default" and not self.config.list_accounts():
                rows = conn.execute(
                    "SELECT * FROM vfs_nodes WHERE account_id = 'default' AND parent_path = ? ORDER BY is_folder DESC, name ASC",
                    (norm,),
                ).fetchall()
            return [self._row_to_node(r) for r in rows]

    def set_sync_status(
        self,
        rel_path: str,
        status: str,
        local_blob_path: Optional[str] = None,
        account_id: Optional[str] = None,
    ) -> None:
        norm = ConfigManager._norm_rel(rel_path)
        acct_id = self._resolve_account_id(account_id)
        with self._lock, self._connect() as conn:
            if local_blob_path is not None:
                conn.execute(
                    "UPDATE vfs_nodes SET sync_status = ?, local_blob_path = ? WHERE account_id = ? AND rel_path = ?",
                    (status, local_blob_path, acct_id, norm),
                )
            else:
                conn.execute(
                    "UPDATE vfs_nodes SET sync_status = ? WHERE account_id = ? AND rel_path = ?",
                    (status, acct_id, norm),
                )
            conn.commit()
        self._notify_status(norm, status)

    def get_status(self, rel_path: str, account_id: Optional[str] = None) -> str:
        node = self.get_node(rel_path, account_id=account_id)
        if not node:
            return "unknown"
        if self.config.is_path_pinned(node.rel_path) and node.sync_status in ("hydrated", "synced", "pinned"):
            return "pinned"
        return node.sync_status

    def _blob_path_for(self, drive_id: str, item_id: str, name: str) -> Path:
        safe_drive = "".join(c if c.isalnum() or c in "-_" else "_" for c in (drive_id or "default"))
        safe_item = "".join(c if c.isalnum() or c in "-_" else "_" for c in item_id)
        return self.blobs_dir / safe_drive / f"{safe_item}_{name}"

    def sync_folder_metadata(
        self,
        folder_rel_path: str = "/",
        recursive: bool = False,
        account_id: Optional[str] = None,
    ) -> List[VFSNode]:
        """
        Fetches folder children from Microsoft Graph for the specified (or active) account,
        updates the account-scoped metadata index, and automatically hydrates any items that
        belong to a pinned ('Always Keep on This Device') folder.
        """
        norm_parent = ConfigManager._norm_rel(folder_rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)
        default_drive = acct.drive_id if acct and acct.drive_id else "default"
        parent_node = self.get_node(norm_parent, account_id=acct_id)

        if parent_node is None or (parent_node.account_id != acct_id and acct_id != "default"):
            parent_node = VFSNode(
                rel_path=norm_parent,
                parent_path="" if norm_parent == "/" else str(Path(norm_parent).parent),
                name="" if norm_parent == "/" else Path(norm_parent).name,
                is_folder=True,
                size=4096,
                mtime=time.time(),
                drive_id=default_drive,
                item_id="root",
                sync_status="pinned" if self.config.is_folder_pinned(norm_parent) else "online-only",
                account_id=acct_id,
            )
            self.upsert_node(parent_node, account_id=acct_id)
        elif norm_parent == "/" and default_drive != "default" and parent_node.drive_id != default_drive:
            parent_node.drive_id = default_drive
            self.upsert_node(parent_node, account_id=acct_id)

        # Mount user-configured SharePoint links belonging to this account whose parent matches norm_parent
        account_sp_links = self.config.list_sharepoint_links(account_id=acct_id if acct_id != "default" else None)
        sp_rel_paths: set[str] = set()
        for sp_link in account_sp_links:
            sp_parent = str(Path(sp_link.relative_path).parent)
            if sp_parent == norm_parent:
                sp_rel_paths.add(sp_link.relative_path)
                sp_node = VFSNode(
                    rel_path=sp_link.relative_path,
                    parent_path=norm_parent,
                    name=sp_link.name,
                    is_folder=sp_link.is_folder,
                    size=4096 if sp_link.is_folder else 0,
                    mtime=time.time(),
                    drive_id=sp_link.drive_id,
                    item_id=sp_link.item_id,
                    site_id=sp_link.site_id,
                    is_sharepoint_link=True,
                    web_url=sp_link.web_url,
                    sync_status="pinned" if (sp_link.full_sync or self.config.is_folder_pinned(sp_link.relative_path)) else "online-only",
                    account_id=acct_id,
                )
                self.upsert_node(sp_node, account_id=acct_id)

        raw_children = self.graph.list_children(
            drive_id=parent_node.drive_id if parent_node.drive_id != "default" else None,
            item_id=parent_node.item_id,
            account=acct,
        )

        discovered_nodes: List[VFSNode] = []
        for item in raw_children:
            name = item.get("name")
            if not name:
                continue
            child_rel = f"/{name}" if norm_parent == "/" else f"{norm_parent}/{name}"
            mtime = parse_iso_timestamp(item.get("lastModifiedDateTime"))
            etag = item.get("eTag", "")

            # Check if this item is a Graph cross-site SharePoint shortcut (`remoteItem`)
            shortcut = extract_remote_item_shortcut(item)
            if shortcut:
                existing_sp = next(
                    (s for s in account_sp_links if s.relative_path == child_rel),
                    None,
                )
                full_sync_flag = (existing_sp.full_sync if existing_sp else False) or self.config.is_path_pinned(child_rel)
                sp_cfg = SharePointLinkConfig(
                    name=name,
                    relative_path=child_rel,
                    source_url=shortcut["web_url"] or item.get("webUrl", ""),
                    site_id=shortcut["site_id"],
                    drive_id=shortcut["drive_id"],
                    item_id=shortcut["item_id"],
                    web_url=shortcut["web_url"] or item.get("webUrl", ""),
                    is_folder=shortcut["is_folder"],
                    full_sync=full_sync_flag,
                    account_id=acct_id if acct_id != "default" else "",
                )
                self.config.add_sharepoint_link(sp_cfg)
                is_pinned = full_sync_flag
                node = VFSNode(
                    rel_path=child_rel,
                    parent_path=norm_parent,
                    name=name,
                    is_folder=shortcut["is_folder"],
                    size=4096 if shortcut["is_folder"] else shortcut["size"],
                    mtime=mtime,
                    drive_id=shortcut["drive_id"],
                    item_id=shortcut["item_id"],
                    site_id=shortcut["site_id"],
                    is_sharepoint_link=True,
                    web_url=shortcut["web_url"],
                    sync_status="pinned" if is_pinned else "online-only",
                    etag=etag,
                    account_id=acct_id,
                )
                self.upsert_node(node, account_id=acct_id)
                discovered_nodes.append(node)
                if node.is_folder and (recursive or is_pinned):
                    self.sync_folder_metadata(node.rel_path, recursive=True, account_id=acct_id)
                elif not node.is_folder and is_pinned:
                    self.ensure_hydrated(node.rel_path, account_id=acct_id)
                continue

            is_folder = "folder" in item
            item_id = item.get("id", "")
            drive_id = item.get("parentReference", {}).get("driveId") or parent_node.drive_id
            site_id = item.get("parentReference", {}).get("siteId") or parent_node.site_id
            size = 4096 if is_folder else int(item.get("size", 0))
            existing = self.get_node(child_rel, account_id=acct_id)

            # Never overwrite locally modified / pending-upload files with stale remote metadata
            if existing and not is_folder and (
                existing.sync_status == "dirty"
                or (acct_id, child_rel) in self._pending_uploads
            ):
                discovered_nodes.append(existing)
                continue

            is_pinned = self.config.is_path_pinned(child_rel)
            local_blob = existing.local_blob_path if existing else ""
            if local_blob and Path(local_blob).exists() and (not existing or existing.etag == etag):
                status = "pinned" if is_pinned else "hydrated"
            else:
                status = "pinned" if (is_folder and is_pinned) else "online-only"

            node = VFSNode(
                rel_path=child_rel,
                parent_path=norm_parent,
                name=name,
                is_folder=is_folder,
                size=size,
                mtime=mtime,
                drive_id=drive_id,
                item_id=item_id,
                site_id=site_id,
                is_sharepoint_link=parent_node.is_sharepoint_link,
                web_url=item.get("webUrl", ""),
                sync_status=status,
                local_blob_path=local_blob,
                etag=etag,
                account_id=acct_id,
            )
            self.upsert_node(node, account_id=acct_id)
            discovered_nodes.append(node)

            # Check if this is an embedded .url / .onedrive-link pointing to another SharePoint site
            if not is_folder and name.lower().endswith((".url", ".onedrive-link", ".webloc")) and size < 65536:
                try:
                    hydrated_shortcut = self.ensure_hydrated(child_rel, account_id=acct_id)
                    content = hydrated_shortcut.read_text(encoding="utf-8", errors="ignore")
                    sp_cfg = self.sp_manager.inspect_and_convert_shortcut_file(
                        rel_parent_path=norm_parent,
                        filename=name,
                        file_content=content,
                        full_sync=is_pinned,
                        account_id=acct_id if acct_id != "default" else None,
                    )
                    if sp_cfg:
                        sp_node = VFSNode(
                            rel_path=sp_cfg.relative_path,
                            parent_path=norm_parent,
                            name=sp_cfg.name,
                            is_folder=sp_cfg.is_folder,
                            size=4096 if sp_cfg.is_folder else 0,
                            mtime=mtime,
                            drive_id=sp_cfg.drive_id,
                            item_id=sp_cfg.item_id,
                            site_id=sp_cfg.site_id,
                            is_sharepoint_link=True,
                            web_url=sp_cfg.web_url,
                            sync_status="pinned" if (sp_cfg.full_sync or is_pinned) else "online-only",
                            account_id=acct_id,
                        )
                        self.upsert_node(sp_node, account_id=acct_id)
                        discovered_nodes.append(sp_node)
                        if sp_node.is_folder and (recursive or sp_cfg.full_sync or is_pinned):
                            self.sync_folder_metadata(sp_node.rel_path, recursive=True, account_id=acct_id)
                except Exception:
                    pass

            if is_folder and (recursive or is_pinned):
                self.sync_folder_metadata(child_rel, recursive=True, account_id=acct_id)
            elif not is_folder and is_pinned:
                self.ensure_hydrated(child_rel, account_id=acct_id)

        # Update parent folder status
        parent_status = "pinned" if self.config.is_folder_pinned(norm_parent) else "synced"
        self.set_sync_status(norm_parent, parent_status, account_id=acct_id)
        return discovered_nodes

    def ensure_hydrated(self, rel_path: str, account_id: Optional[str] = None) -> Path:
        """
        On-Demand Hydration:
        If the file at `rel_path` is already cached locally, returns its local Path immediately.
        Otherwise downloads it from Microsoft Graph (OneDrive or linked SharePoint site) on-the-fly,
        updates its sync status, and returns the local cache Path.
        """
        norm = ConfigManager._norm_rel(rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)
        node = self.get_node(norm, account_id=acct_id)
        if not node:
            raise FileNotFoundError(f"OneDrive path not found: {norm}")
        if node.is_folder:
            raise IsADirectoryError(f"Path is a folder: {norm}")

        if node.local_blob_path:
            existing_path = Path(node.local_blob_path)
            if existing_path.exists():
                if (
                    node.sync_status in ("hydrated", "pinned", "syncing", "local-temp", "dirty")
                    or self._is_local_only_node(node)
                    or existing_path.stat().st_size == node.size
                ):
                    return existing_path

        if self._is_local_only_node(node):
            staging_dir = self.config.cache_dir / "staging"
            staging_dir.mkdir(parents=True, exist_ok=True)
            local_path = Path(node.local_blob_path) if node.local_blob_path else (
                staging_dir / f"{uuid.uuid4().hex[:10]}_{node.name}"
            )
            local_path.parent.mkdir(parents=True, exist_ok=True)
            if not local_path.exists():
                local_path.write_bytes(b"")
            self.set_sync_status(norm, "local-temp", local_blob_path=str(local_path), account_id=acct_id)
            return local_path

        dest = self._blob_path_for(node.drive_id, node.item_id, node.name)
        self.set_sync_status(norm, "syncing", account_id=acct_id)
        try:
            self.graph.download_item_to_path(
                drive_id=node.drive_id if node.drive_id != "default" else None,
                item_id=node.item_id,
                dest_path=dest,
                account=acct,
            )
            os.utime(dest, (node.mtime, node.mtime))
            final_status = "pinned" if self.config.is_path_pinned(norm) else "hydrated"
            self.set_sync_status(norm, final_status, local_blob_path=str(dest), account_id=acct_id)
            return dest
        except Exception:
            self.set_sync_status(norm, "error", account_id=acct_id)
            raise

    def dehydrate_path(self, rel_path: str, account_id: Optional[str] = None) -> None:
        """
        'Free Up Space': Converts a file or folder back to Online-Only on-demand mode,
        removing local cached file blobs while keeping metadata in the virtual filesystem.
        """
        norm = ConfigManager._norm_rel(rel_path)
        acct_id = self._resolve_account_id(account_id)
        node = self.get_node(norm, account_id=acct_id)
        if not node:
            return
        if node.is_folder:
            self.config.unpin_folder(norm)
            for child in self.list_children(norm, account_id=acct_id):
                self.dehydrate_path(child.rel_path, account_id=acct_id)
            self.set_sync_status(norm, "online-only", account_id=acct_id)
        else:
            self.config.unpin_file(norm)
            if node.local_blob_path:
                blob = Path(node.local_blob_path)
                if blob.exists():
                    try:
                        blob.unlink()
                    except OSError:
                        pass
            self.set_sync_status(norm, "online-only", local_blob_path="", account_id=acct_id)

    def set_folder_full_sync(
        self,
        rel_path: str,
        enabled: bool = True,
        account_id: Optional[str] = None,
    ) -> None:
        """
        Enables or disables Full Sync ('Always Keep on This Device') on a folder or file.
        When enabled, recursively syncs and hydrates all files in the folder (including
        embedded SharePoint links). When disabled, dehydrates files to free up space.
        """
        norm = ConfigManager._norm_rel(rel_path)
        acct_id = self._resolve_account_id(account_id)
        node = self.get_node(norm, account_id=acct_id)
        if node and not node.is_folder:
            if enabled:
                self.config.pin_file(norm)
                self.ensure_hydrated(norm, account_id=acct_id)
            else:
                self.dehydrate_path(norm, account_id=acct_id)
            return

        if enabled:
            self.config.pin_folder(norm)
            self.set_sync_status(norm, "syncing", account_id=acct_id)
            self.sync_folder_metadata(norm, recursive=True, account_id=acct_id)
            # Hydrate any existing indexed children as well
            self._hydrate_existing_subtree(norm, account_id=acct_id)
            self.set_sync_status(norm, "pinned", account_id=acct_id)
        else:
            self.dehydrate_path(norm, account_id=acct_id)

    def _hydrate_existing_subtree(self, folder_rel_path: str, account_id: Optional[str] = None) -> None:
        acct_id = self._resolve_account_id(account_id)
        for child in self.list_children(folder_rel_path, account_id=acct_id):
            if child.is_folder:
                self._hydrate_existing_subtree(child.rel_path, account_id=acct_id)
                self.set_sync_status(child.rel_path, "pinned", account_id=acct_id)
            else:
                self.ensure_hydrated(child.rel_path, account_id=acct_id)

    def create_or_update_local_file(
        self,
        rel_path: str,
        content_path: Path,
        account_id: Optional[str] = None,
        allow_deferred_retry: bool = False,
    ) -> VFSNode:
        """
        Writes a newly created or modified file from FUSE to Microsoft Graph
        (OneDrive or linked SharePoint site) and updates the local metadata index.
        Transient editor lock/swap/temp files remain local-only so SharePoint/OneDrive
        never rejects them and atomic rename saves work seamlessly.
        """
        norm = ConfigManager._norm_rel(rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)
        parent_rel = ConfigManager._norm_rel(str(Path(norm).parent))
        filename = Path(norm).name
        parent_node = self.get_node(parent_rel, account_id=acct_id)
        if not parent_node:
            raise FileNotFoundError(f"Parent folder not found: {parent_rel}")

        existing = self.get_node(norm, account_id=acct_id)
        st = content_path.stat()

        # Keep transient editor lock/temp files purely local (no Graph upload)
        if is_transient_editor_file(filename) and (existing is None or self._is_local_only_node(existing)):
            local_item_id = existing.item_id if existing else f"local-temp-{uuid.uuid4().hex}"
            node = VFSNode(
                rel_path=norm,
                parent_path=parent_rel,
                name=filename,
                is_folder=False,
                size=st.st_size,
                mtime=st.st_mtime,
                drive_id=parent_node.drive_id,
                item_id=local_item_id,
                site_id=parent_node.site_id,
                is_sharepoint_link=parent_node.is_sharepoint_link,
                web_url="",
                sync_status="local-temp",
                local_blob_path=str(content_path),
                etag="",
                account_id=acct_id,
            )
            self.upsert_node(node, account_id=acct_id)
            return node

        existing_item_id = (
            existing.item_id
            if (existing and not existing.is_folder and not self._is_local_only_node(existing))
            else None
        )
        target_drive = (
            existing.drive_id
            if (existing and existing.drive_id and existing.drive_id != "default")
            else (parent_node.drive_id if parent_node.drive_id != "default" else None)
        )

        self.set_sync_status(norm, "syncing", account_id=acct_id)
        try:
            uploaded = self.graph.upload_file(
                drive_id=target_drive,
                parent_id=parent_node.item_id,
                filename=filename,
                local_path=content_path,
                account=acct,
                existing_item_id=existing_item_id,
            )
        except Exception:
            if not allow_deferred_retry:
                self.set_sync_status(norm, "error", account_id=acct_id)
                raise
            # Preserve local changes on disk and retry upload in background so Autosave never fails with EIO
            fallback_item_id = existing_item_id or (existing.item_id if existing else f"staging-{uuid.uuid4().hex}")
            fallback_drive = target_drive or parent_node.drive_id or "default"
            dest_blob = (
                Path(existing.local_blob_path)
                if (existing and existing.local_blob_path and Path(existing.local_blob_path).parent.exists())
                else self._blob_path_for(fallback_drive, fallback_item_id, filename)
            )
            self._atomic_copy_file(content_path, dest_blob)
            dirty_node = VFSNode(
                rel_path=norm,
                parent_path=parent_rel,
                name=filename,
                is_folder=False,
                size=dest_blob.stat().st_size,
                mtime=st.st_mtime,
                drive_id=fallback_drive,
                item_id=fallback_item_id,
                site_id=existing.site_id if existing else parent_node.site_id,
                is_sharepoint_link=existing.is_sharepoint_link if existing else parent_node.is_sharepoint_link,
                web_url=existing.web_url if existing else "",
                sync_status="dirty",
                local_blob_path=str(dest_blob),
                etag=existing.etag if existing else "",
                account_id=acct_id,
            )
            self.upsert_node(dirty_node, account_id=acct_id)
            self._schedule_deferred_upload(acct_id, norm, dest_blob)
            return dirty_node

        with self._lock:
            self._pending_uploads.pop((acct_id, norm), None)

        item_id = uploaded.get("id") or existing_item_id or f"local-{int(time.time())}"
        drive_id = uploaded.get("parentReference", {}).get("driveId") or (target_drive or parent_node.drive_id)

        # Keep existing blob path if already inside blobs_dir and being written directly (keeps open fds consistent)
        if (
            existing
            and existing.local_blob_path
            and Path(existing.local_blob_path).exists()
            and content_path.resolve() == Path(existing.local_blob_path).resolve()
            and str(self.blobs_dir.resolve()) in str(Path(existing.local_blob_path).resolve())
        ):
            dest_blob = Path(existing.local_blob_path)
        else:
            dest_blob = self._blob_path_for(drive_id, item_id, filename)
            self._atomic_copy_file(content_path, dest_blob)

        is_pinned = self.config.is_path_pinned(norm)
        remote_mtime = parse_iso_timestamp(uploaded.get("lastModifiedDateTime"))
        node = VFSNode(
            rel_path=norm,
            parent_path=parent_rel,
            name=filename,
            is_folder=False,
            size=dest_blob.stat().st_size,
            mtime=max(st.st_mtime, remote_mtime),
            drive_id=drive_id,
            item_id=item_id,
            site_id=parent_node.site_id,
            is_sharepoint_link=parent_node.is_sharepoint_link,
            web_url=uploaded.get("webUrl") or (existing.web_url if existing else ""),
            sync_status="pinned" if is_pinned else "hydrated",
            local_blob_path=str(dest_blob),
            etag=uploaded.get("eTag", ""),
            account_id=acct_id,
        )
        self.upsert_node(node, account_id=acct_id)
        return node

    def create_remote_folder(self, rel_path: str, account_id: Optional[str] = None) -> VFSNode:
        norm = ConfigManager._norm_rel(rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)
        parent_rel = ConfigManager._norm_rel(str(Path(norm).parent))
        folder_name = Path(norm).name
        parent_node = self.get_node(parent_rel, account_id=acct_id)
        if not parent_node:
            raise FileNotFoundError(f"Parent folder not found: {parent_rel}")

        created = self.graph.create_folder(
            drive_id=parent_node.drive_id if parent_node.drive_id != "default" else None,
            parent_id=parent_node.item_id,
            folder_name=folder_name,
            account=acct,
        )
        is_pinned = self.config.is_folder_pinned(norm)
        node = VFSNode(
            rel_path=norm,
            parent_path=parent_rel,
            name=folder_name,
            is_folder=True,
            size=4096,
            mtime=parse_iso_timestamp(created.get("lastModifiedDateTime")),
            drive_id=created.get("parentReference", {}).get("driveId") or parent_node.drive_id,
            item_id=created.get("id") or folder_name,
            site_id=parent_node.site_id,
            is_sharepoint_link=parent_node.is_sharepoint_link,
            web_url=created.get("webUrl", ""),
            sync_status="pinned" if is_pinned else "synced",
            etag=created.get("eTag", ""),
            account_id=acct_id,
        )
        self.upsert_node(node, account_id=acct_id)
        return node

    def update_node_times(self, rel_path: str, mtime: float, account_id: Optional[str] = None) -> None:
        """Updates mtime in SQLite metadata and on any hydrated local blob (used by FUSE utimens)."""
        norm = ConfigManager._norm_rel(rel_path)
        acct_id = self._resolve_account_id(account_id)
        node = self.get_node(norm, account_id=acct_id)
        if not node:
            raise FileNotFoundError(f"OneDrive path not found: {norm}")
        if node.local_blob_path and Path(node.local_blob_path).exists():
            try:
                os.utime(node.local_blob_path, (mtime, mtime))
            except OSError:
                pass
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE vfs_nodes SET mtime = ? WHERE account_id = ? AND rel_path = ?",
                (float(mtime), acct_id, norm),
            )
            conn.commit()

    def rename_path(
        self,
        old_rel_path: str,
        new_rel_path: str,
        flags: int = 0,
        account_id: Optional[str] = None,
    ) -> VFSNode:
        """
        POSIX-compliant rename / move / atomic-save replace for On-Demand FUSE mounts.
        Handles:
        - Direct file & folder renaming and moving via Microsoft Graph PATCH /items/{id}
        - Atomic editor save / autosave (rename of local temp/staging file over an existing target,
          updating the target in-place via its existing Graph item_id to preserve version history)
        - RENAME_NOREPLACE (1) and rejects RENAME_EXCHANGE (2) with EINVAL
        - Cross-drive moves (file hydrate+upload+delete, folder EXDEV)
        """
        RENAME_NOREPLACE = 1
        RENAME_EXCHANGE = 2

        if flags & RENAME_EXCHANGE:
            raise OSError(errno.EINVAL, "RENAME_EXCHANGE not supported")

        old_norm = ConfigManager._norm_rel(old_rel_path)
        new_norm = ConfigManager._norm_rel(new_rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)

        src = self.get_node(old_norm, account_id=acct_id)
        if not src:
            raise FileNotFoundError(f"Source path not found: {old_norm}")
        if old_norm == new_norm:
            return src
        if src.is_folder and new_norm.startswith(old_norm.rstrip("/") + "/"):
            raise OSError(errno.EINVAL, f"Cannot move folder into itself: {old_norm} -> {new_norm}")

        dst = self.get_node(new_norm, account_id=acct_id)
        if (flags & RENAME_NOREPLACE) and dst is not None:
            raise FileExistsError(f"Destination already exists: {new_norm}")

        new_parent_rel = ConfigManager._norm_rel(str(Path(new_norm).parent))
        new_name = Path(new_norm).name
        new_parent = self.get_node(new_parent_rel, account_id=acct_id)
        if not new_parent:
            raise FileNotFoundError(f"Destination parent not found: {new_parent_rel}")
        if not new_parent.is_folder:
            raise NotADirectoryError(f"Destination parent is not a directory: {new_parent_rel}")

        if dst is not None:
            if src.is_folder and not dst.is_folder:
                raise NotADirectoryError(f"Cannot overwrite non-directory with directory: {new_norm}")
            if not src.is_folder and dst.is_folder:
                raise IsADirectoryError(f"Cannot overwrite directory with file: {new_norm}")
            if src.is_folder and dst.is_folder and self.list_children(new_norm, account_id=acct_id):
                raise OSError(errno.ENOTEMPTY, f"Destination directory not empty: {new_norm}")

        src_local_only = self._is_local_only_node(src)
        dst_local_only = self._is_local_only_node(dst) if dst is not None else False

        # CASE 1: Atomic save / replace onto an existing file (e.g., LibreOffice, Qt QSaveFile, GIO)
        if not src.is_folder and dst is not None and not dst.is_folder:
            if src_local_only and (dst_local_only or is_transient_editor_file(new_name)):
                # Local temp replacing local temp
                old_dst_blob = dst.local_blob_path
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "DELETE FROM vfs_nodes WHERE account_id = ? AND rel_path = ?",
                        (acct_id, old_norm),
                    )
                    conn.execute(
                        """
                        UPDATE vfs_nodes
                        SET parent_path = ?, name = ?, size = ?, mtime = ?, local_blob_path = ?, sync_status = ?
                        WHERE account_id = ? AND rel_path = ?
                        """,
                        (new_parent_rel, new_name, src.size, src.mtime, src.local_blob_path, "local-temp", acct_id, new_norm),
                    )
                    conn.commit()
                if old_dst_blob and old_dst_blob != src.local_blob_path and Path(old_dst_blob).exists():
                    try:
                        Path(old_dst_blob).unlink()
                    except OSError:
                        pass
                return self.get_node(new_norm, account_id=acct_id) or dst

            if src.local_blob_path and Path(src.local_blob_path).exists() and not dst_local_only:
                src_blob = Path(src.local_blob_path)
                updated_dst = self.create_or_update_local_file(
                    new_norm,
                    src_blob,
                    account_id=acct_id,
                    allow_deferred_retry=True,
                )
                # If source had also been uploaded remotely (e.g. QSaveFile temp name), remove remote temp item
                if not src_local_only:
                    try:
                        self.graph.delete_item(
                            drive_id=src.drive_id if src.drive_id != "default" else None,
                            item_id=src.item_id,
                            account=acct,
                        )
                    except Exception:
                        pass
                with self._lock, self._connect() as conn:
                    self._pending_uploads.pop((acct_id, old_norm), None)
                    conn.execute(
                        "DELETE FROM vfs_nodes WHERE account_id = ? AND rel_path = ?",
                        (acct_id, old_norm),
                    )
                    conn.commit()
                if src_blob.exists() and updated_dst.local_blob_path:
                    try:
                        if src_blob.resolve() != Path(updated_dst.local_blob_path).resolve():
                            src_blob.unlink()
                    except OSError:
                        pass
                self._notify_status(old_norm, "deleted")
                return updated_dst

            # Online-only remote file overwriting an existing file: remove destination then rename source
            self.delete_path(new_norm, account_id=acct_id)
            dst = None

        # CASE 2: Source is a local-only temp/staging file being renamed to a new path (dst is None)
        if src_local_only and not src.is_folder:
            if is_transient_editor_file(new_name):
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE vfs_nodes SET rel_path = ?, parent_path = ?, name = ? WHERE account_id = ? AND rel_path = ?",
                        (new_norm, new_parent_rel, new_name, acct_id, old_norm),
                    )
                    conn.commit()
                return self.get_node(new_norm, account_id=acct_id) or src

            src_blob = Path(src.local_blob_path) if src.local_blob_path else None
            if not src_blob or not src_blob.exists():
                raise FileNotFoundError(f"Staging file missing for {old_norm}")
            created_node = self.create_or_update_local_file(
                new_norm,
                src_blob,
                account_id=acct_id,
                allow_deferred_retry=True,
            )
            with self._lock, self._connect() as conn:
                self._pending_uploads.pop((acct_id, old_norm), None)
                conn.execute(
                    "DELETE FROM vfs_nodes WHERE account_id = ? AND rel_path = ?",
                    (acct_id, old_norm),
                )
                conn.commit()
            if src_blob.exists() and created_node.local_blob_path:
                try:
                    if src_blob.resolve() != Path(created_node.local_blob_path).resolve():
                        src_blob.unlink()
                except OSError:
                    pass
            self._notify_status(old_norm, "deleted")
            return created_node

        # CASE 3: Standard rename or move of a real remote file or folder
        if dst is not None:
            self.delete_path(new_norm, account_id=acct_id)

        same_parent = src.parent_path == new_parent_rel
        same_drive = (
            src.drive_id == new_parent.drive_id
            or src.drive_id == "default"
            or new_parent.drive_id == "default"
        )

        if not same_drive:
            if src.is_folder:
                raise OSError(errno.EXDEV, "Cross-drive folder move requires copy and delete")
            local_blob = self.ensure_hydrated(old_norm, account_id=acct_id)
            created_node = self.create_or_update_local_file(
                new_norm,
                local_blob,
                account_id=acct_id,
                allow_deferred_retry=True,
            )
            self.delete_path(old_norm, account_id=acct_id)
            return created_node

        patched = self.graph.rename_or_move_item(
            drive_id=src.drive_id if src.drive_id != "default" else None,
            item_id=src.item_id,
            new_name=new_name,
            new_parent_id=None if same_parent else new_parent.item_id,
            account=acct,
        )
        new_mtime = (
            parse_iso_timestamp(patched.get("lastModifiedDateTime"))
            if patched.get("lastModifiedDateTime")
            else src.mtime
        )
        new_etag = patched.get("eTag") or src.etag
        new_web_url = patched.get("webUrl") or src.web_url

        # Keep existing local_blob_path on disk so any already-open file descriptors stay valid!
        old_prefix = old_norm.rstrip("/") + "/"
        new_prefix = new_norm.rstrip("/") + "/"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE vfs_nodes
                SET rel_path = ?, parent_path = ?, name = ?, mtime = ?, etag = ?, web_url = ?,
                    site_id = ?, is_sharepoint_link = ?
                WHERE account_id = ? AND rel_path = ?
                """,
                (
                    new_norm,
                    new_parent_rel,
                    new_name,
                    new_mtime,
                    new_etag,
                    new_web_url,
                    new_parent.site_id if not same_parent else src.site_id,
                    1 if (new_parent.is_sharepoint_link if not same_parent else src.is_sharepoint_link) else 0,
                    acct_id,
                    old_norm,
                ),
            )
            if src.is_folder:
                descendants = conn.execute(
                    "SELECT rel_path, parent_path FROM vfs_nodes WHERE account_id = ? AND rel_path LIKE ?",
                    (acct_id, old_prefix + "%"),
                ).fetchall()
                for row in descendants:
                    old_d_rel = row["rel_path"]
                    old_d_parent = row["parent_path"]
                    new_d_rel = new_prefix + old_d_rel[len(old_prefix) :]
                    if old_d_parent == old_norm:
                        new_d_parent = new_norm
                    elif old_d_parent.startswith(old_prefix):
                        new_d_parent = new_prefix + old_d_parent[len(old_prefix) :]
                    else:
                        new_d_parent = old_d_parent
                    conn.execute(
                        "UPDATE vfs_nodes SET rel_path = ?, parent_path = ? WHERE account_id = ? AND rel_path = ?",
                        (new_d_rel, new_d_parent, acct_id, old_d_rel),
                    )
            pending_blob = self._pending_uploads.pop((acct_id, old_norm), None)
            if pending_blob is not None:
                self._pending_uploads[(acct_id, new_norm)] = pending_blob
            conn.commit()

        # Update pinned paths in config if the renamed item was pinned
        if src.is_folder and old_norm in self.config.data.get("pinned_folders", []):
            self.config.unpin_folder(old_norm)
            self.config.pin_folder(new_norm)
        elif not src.is_folder and old_norm in self.config.data.get("pinned_files", []):
            self.config.unpin_file(old_norm)
            self.config.pin_file(new_norm)

        updated = self.get_node(new_norm, account_id=acct_id)
        self._notify_status(old_norm, "deleted")
        if updated:
            self._notify_status(new_norm, updated.sync_status)
            return updated
        return src

    def delete_path(
        self,
        rel_path: str,
        account_id: Optional[str] = None,
        expect_dir: Optional[bool] = None,
    ) -> None:
        norm = ConfigManager._norm_rel(rel_path)
        acct = self._resolve_account(account_id)
        acct_id = acct.account_id if acct else self._resolve_account_id(account_id)
        node = self.get_node(norm, account_id=acct_id)
        if not node:
            if expect_dir is not None:
                raise FileNotFoundError(f"Path not found: {norm}")
            return
        if expect_dir is True:
            if not node.is_folder:
                raise NotADirectoryError(f"Not a directory: {norm}")
            if self.list_children(norm, account_id=acct_id):
                raise OSError(errno.ENOTEMPTY, f"Directory not empty: {norm}")
        elif expect_dir is False and node.is_folder:
            raise IsADirectoryError(f"Is a directory: {norm}")

        if not self._is_local_only_node(node):
            self.graph.delete_item(
                drive_id=node.drive_id if node.drive_id != "default" else None,
                item_id=node.item_id,
                account=acct,
            )
        if node.local_blob_path and Path(node.local_blob_path).exists():
            try:
                Path(node.local_blob_path).unlink()
            except OSError:
                pass
        with self._lock, self._connect() as conn:
            self._pending_uploads.pop((acct_id, norm), None)
            conn.execute(
                "DELETE FROM vfs_nodes WHERE account_id = ? AND (rel_path = ? OR rel_path LIKE ?)",
                (acct_id, norm, norm.rstrip("/") + "/%"),
            )
            conn.commit()
        self._notify_status(norm, "deleted")

    def switch_active_account(self, account_id: str, sync_root: bool = True) -> Optional[VFSNode]:
        """Switches the active OneDrive account (Personal or Business) and refreshes root metadata."""
        self.config.set_active_account(account_id)
        acct = self.config.get_active_account()
        if not acct:
            return None
        root_node = self.get_node("/", account_id=acct.account_id)
        if root_node is None:
            root_node = VFSNode(
                rel_path="/",
                parent_path="",
                name="",
                is_folder=True,
                size=4096,
                mtime=time.time(),
                drive_id=acct.drive_id or "default",
                item_id="root",
                sync_status="synced",
                account_id=acct.account_id,
            )
            self.upsert_node(root_node, account_id=acct.account_id)
        elif root_node.drive_id != (acct.drive_id or "default"):
            root_node.drive_id = acct.drive_id or "default"
            self.upsert_node(root_node, account_id=acct.account_id)
        if sync_root:
            self.sync_folder_metadata("/", recursive=False, account_id=acct.account_id)
        return self.get_node("/", account_id=acct.account_id)

    def auto_discover_sharepoint_shortcuts(
        self,
        index_children: bool = True,
        account_id: Optional[str] = None,
    ) -> List[SharePointLinkConfig]:
        """
        Scans the OneDrive root (with Prefer: Include-Feature=AddToOneDrive) to auto-discover
        all SharePoint folder shortcuts ('Add shortcut to My files') and .url links,
        registers them in config.json, and optionally indexes their immediate children.
        """
        acct_id = self._resolve_account_id(account_id)
        filter_acct = acct_id if acct_id != "default" else None
        self.sync_folder_metadata("/", recursive=False, account_id=acct_id)
        links = self.config.list_sharepoint_links(account_id=filter_acct)
        if index_children:
            for link in links:
                if link.is_folder:
                    try:
                        self.sync_folder_metadata(link.relative_path, recursive=link.full_sync, account_id=acct_id)
                    except Exception:
                        pass
        return self.config.list_sharepoint_links(account_id=filter_acct)

    @staticmethod
    def _apply_local_xattrs(target_path: Path, status: str, is_sharepoint: bool = False, web_url: str = "") -> None:
        """Sets user.onedrive.* extended attributes on a real local file/folder for Dolphin overlay badges."""
        try:
            os.setxattr(str(target_path), "user.onedrive.status", status.encode("utf-8"))
            os.setxattr(str(target_path), "user.onedrive.is_sharepoint", b"1" if is_sharepoint else b"0")
            if web_url:
                os.setxattr(str(target_path), "user.onedrive.web_url", web_url.encode("utf-8"))
        except OSError:
            pass

    def _resolve_custom_dir_account_id(self, sync_dir: CustomSyncDirConfig) -> str:
        if sync_dir.account_id and self.config.get_account(sync_dir.account_id):
            return sync_dir.account_id
        if sync_dir.drive_id:
            by_drive = self.config.get_account_for_drive(sync_dir.drive_id)
            if by_drive:
                return by_drive.account_id
        local_lower = sync_dir.local_dir_path.lower()
        accounts = self.config.list_accounts()
        if len(accounts) > 1:
            if "personal" in local_lower:
                for a in accounts:
                    if a.account_type == "personal":
                        return a.account_id
            for a in accounts:
                if a.account_type == "business":
                    domain_part = a.email.split("@")[-1].split(".")[0].lower() if "@" in a.email else ""
                    if "business" in local_lower or (domain_part and domain_part in local_lower):
                        return a.account_id
        return self._resolve_account_id()

    def sync_custom_directory(self, sync_dir: CustomSyncDirConfig) -> int:
        """
        Synchronizes a mapped OneDrive or SharePoint folder (`sync_dir.remote_rel_path`)
        with a custom local directory (`sync_dir.local_dir_path`) for its bound `account_id`.
        Supports two modes:
        - `on_demand` (or `on_demand_fuse`): Indexes remote metadata without downloading file contents
          upfront and mounts an on-demand FUSE3 virtual filesystem at `local_dir_path` rooted at
          `remote_rel_path` (files hydrate on-the-fly only when opened).
        - `full_sync`: Bidirectionally mirrors all files locally on disk and stamps Dolphin xattr badges.
        Returns the number of indexed/synced items.
        """
        from .fuse_fs import OneDriveFuseFS, is_onedrive_mounted, is_stale_fuse_mount, unmount_path_gracefully

        target_acct_id = self._resolve_custom_dir_account_id(sync_dir)
        if target_acct_id and target_acct_id != "default" and sync_dir.account_id != target_acct_id:
            sync_dir.account_id = target_acct_id
            self.config.add_custom_sync_dir(sync_dir)

        remote_root = ConfigManager._norm_rel(sync_dir.remote_rel_path)
        local_root = Path(os.path.abspath(os.path.expanduser(sync_dir.local_dir_path)))
        if is_stale_fuse_mount(local_root):
            unmount_path_gracefully(local_root)
        local_root.mkdir(parents=True, exist_ok=True)
        mode = (sync_dir.sync_mode or "on_demand").strip().lower()

        if mode in ("on_demand", "on_demand_fuse", "online-only", "on-demand"):
            # On-Demand mode: only fetch metadata (do not download files upfront) and mount FUSE at local_root
            if remote_root != "/" and self.get_node(remote_root, account_id=target_acct_id) is None:
                self.sync_folder_metadata("/", recursive=False, account_id=target_acct_id)
            children = self.sync_folder_metadata(remote_root, recursive=False, account_id=target_acct_id)

            key = str(local_root)
            existing_mnt = self._custom_fuse_mounts.get(key)
            if (
                existing_mnt is None
                or existing_mnt.root_rel_path != remote_root
                or getattr(existing_mnt, "account_id", None) != target_acct_id
            ):
                if existing_mnt is not None:
                    existing_mnt.unmount()
                existing_mnt = OneDriveFuseFS(
                    sync_engine=self,
                    mountpoint=local_root,
                    root_rel_path=remote_root,
                    account_id=target_acct_id,
                )
                self._custom_fuse_mounts[key] = existing_mnt
            existing_mnt.start_in_background()
            return len(children)

        # If switching from on_demand to full_sync, unmount any custom FUSE mount at local_root first
        key = str(local_root)
        if key in self._custom_fuse_mounts:
            try:
                self._custom_fuse_mounts.pop(key).unmount()
            except Exception:
                pass
        elif is_onedrive_mounted(local_root):
            unmount_path_gracefully(local_root)

        # 1. Refresh remote subtree metadata for full_sync
        if remote_root != "/" and self.get_node(remote_root, account_id=target_acct_id) is None:
            self.sync_folder_metadata("/", recursive=False, account_id=target_acct_id)
        self.sync_folder_metadata(remote_root, recursive=True, account_id=target_acct_id)
        root_node = self.get_node(remote_root, account_id=target_acct_id)
        if not root_node:
            raise FileNotFoundError(f"Remote path not found in OneDrive/SharePoint: {remote_root}")

        self._apply_local_xattrs(
            local_root,
            status="pinned",
            is_sharepoint=root_node.is_sharepoint_link,
            web_url=root_node.web_url,
        )

        synced_count = 0

        def _sync_subtree(curr_remote_rel: str, curr_local_dir: Path) -> None:
            nonlocal synced_count
            curr_local_dir.mkdir(parents=True, exist_ok=True)
            remote_children = {c.name: c for c in self.list_children(curr_remote_rel, account_id=target_acct_id)}

            # Download / update remote items to local custom directory
            for name, child in remote_children.items():
                local_target = curr_local_dir / name
                if child.is_folder:
                    local_target.mkdir(parents=True, exist_ok=True)
                    self.set_sync_status(child.rel_path, "pinned", account_id=target_acct_id)
                    self._apply_local_xattrs(
                        local_target,
                        status="pinned",
                        is_sharepoint=child.is_sharepoint_link,
                        web_url=child.web_url,
                    )
                    synced_count += 1
                    _sync_subtree(child.rel_path, local_target)
                else:
                    need_download = True
                    if local_target.exists():
                        st = local_target.stat()
                        if st.st_size == child.size and abs(st.st_mtime - child.mtime) < 2.0:
                            need_download = False
                        elif st.st_mtime > child.mtime + 2.0:
                            # Local file is newer than remote -> upload local changes to Graph
                            self._apply_local_xattrs(local_target, status="syncing", is_sharepoint=child.is_sharepoint_link)
                            updated = self.create_or_update_local_file(
                                child.rel_path,
                                local_target,
                                account_id=target_acct_id,
                            )
                            os.utime(local_target, (updated.mtime, updated.mtime))
                            need_download = False
                    if need_download:
                        self._apply_local_xattrs(local_target, status="syncing", is_sharepoint=child.is_sharepoint_link)
                        blob_path = self.ensure_hydrated(child.rel_path, account_id=target_acct_id)
                        shutil.copy2(blob_path, local_target)
                        os.utime(local_target, (child.mtime, child.mtime))
                    self.set_sync_status(child.rel_path, "pinned", account_id=target_acct_id)
                    self._apply_local_xattrs(
                        local_target,
                        status="pinned",
                        is_sharepoint=child.is_sharepoint_link,
                        web_url=child.web_url,
                    )
                    synced_count += 1

            # Upload any new local files/folders created in the custom directory
            for local_entry in sorted(curr_local_dir.iterdir(), key=lambda p: p.name):
                if local_entry.name.startswith(".") or local_entry.name.endswith(".part"):
                    continue
                if local_entry.name in remote_children:
                    continue
                child_rel = f"/{local_entry.name}" if curr_remote_rel == "/" else f"{curr_remote_rel}/{local_entry.name}"
                if local_entry.is_dir():
                    created_folder = self.create_remote_folder(child_rel, account_id=target_acct_id)
                    self._apply_local_xattrs(
                        local_entry,
                        status="pinned",
                        is_sharepoint=created_folder.is_sharepoint_link,
                        web_url=created_folder.web_url,
                    )
                    synced_count += 1
                    _sync_subtree(child_rel, local_entry)
                elif local_entry.is_file():
                    self._apply_local_xattrs(local_entry, status="syncing", is_sharepoint=root_node.is_sharepoint_link)
                    uploaded_node = self.create_or_update_local_file(
                        child_rel,
                        local_entry,
                        account_id=target_acct_id,
                    )
                    self._apply_local_xattrs(
                        local_entry,
                        status="pinned",
                        is_sharepoint=uploaded_node.is_sharepoint_link,
                        web_url=uploaded_node.web_url,
                    )
                    synced_count += 1

        _sync_subtree(remote_root, local_root)
        return synced_count

    def sync_all_custom_directories(self) -> Dict[str, int]:
        """Synchronizes all enabled custom sync directories and returns {local_dir_path: synced_count}."""
        results: Dict[str, int] = {}
        for sync_dir in self.config.list_custom_sync_dirs():
            if not sync_dir.enabled:
                continue
            results[sync_dir.local_dir_path] = self.sync_custom_directory(sync_dir)
        return results
