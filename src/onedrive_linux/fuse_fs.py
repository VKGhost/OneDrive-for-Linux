"""
Python FUSE3 Virtual Filesystem controller using libonedrive_fuse.so.
Provides on-demand hydration when files are opened, full folder synchronization when pinned,
embedded SharePoint cross-site folder traversal, custom directory on-demand subfolder mounts,
and extended attributes for Dolphin overlays.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

from .config import ConfigManager
from .sync_engine import SyncEngine, is_transient_editor_file

CB_GETATTR = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_int),
    ctypes.POINTER(ctypes.c_int64),
    ctypes.POINTER(ctypes.c_double),
)
CB_READDIR = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_char),
    ctypes.c_int,
)
CB_HYDRATE = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_char),
    ctypes.c_int,
)
CB_FLUSH = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_char_p,
)
CB_MKDIR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)
CB_UNLINK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)
CB_RMDIR = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)
CB_RENAME = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
CB_UTIMENS = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_double)
CB_GETXATTR = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_char),
    ctypes.c_int,
)


_ACTIVE_FUSE_INSTANCES: list["OneDriveFuseFS"] = []
_WATCHDOG_PIPE_WRITE_FD: Optional[int] = None
_WATCHDOG_PROC: Optional[subprocess.Popen] = None
_WATCHDOG_LOCK = threading.Lock()


def decode_proc_mount_path(raw: str) -> str:
    """Decodes octal escapes (e.g. \\040 for space) in /proc/mounts paths."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def list_mounted_onedrive_fuse_paths() -> List[str]:
    """Returns all active or stale fuse.onedrive-linux-fuse mountpoints from /proc/mounts."""
    mounted: List[str] = []
    proc_mounts = Path("/proc/mounts")
    if not proc_mounts.exists():
        return mounted
    try:
        for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                src, mnt, fstype = parts[0], parts[1], parts[2]
                if "onedrive-linux-fuse" in src or "onedrive-linux-fuse" in fstype:
                    decoded = decode_proc_mount_path(mnt)
                    if decoded not in mounted:
                        mounted.append(decoded)
    except Exception:
        pass
    return mounted


def is_stale_fuse_mount(path: str | Path) -> bool:
    """Returns True if `path` is a disconnected FUSE mount (ENOTCONN / errno 107)."""
    try:
        os.lstat(str(path))
        return False
    except OSError as exc:
        return exc.errno in (errno.ENOTCONN, errno.EIO)


def is_onedrive_mounted(path: str | Path) -> bool:
    """Returns True if `path` is currently mounted in /proc/mounts or os.path.ismount."""
    norm = os.path.abspath(os.path.expanduser(str(path)))
    if norm in list_mounted_onedrive_fuse_paths():
        return True
    if is_stale_fuse_mount(norm):
        return True
    try:
        return os.path.ismount(norm)
    except OSError:
        return False


def unmount_path_gracefully(mountpoint: str | Path) -> bool:
    """
    Gracefully liberates a FUSE mountpoint (including paths with spaces/apostrophes
    or disconnected ENOTCONN mounts) using fusermount3 / fusermount / umount.
    """
    target = os.path.abspath(os.path.expanduser(str(mountpoint)))
    if not is_onedrive_mounted(target):
        return True

    cmds = [
        ["fusermount3", "-u", target],
        ["fusermount", "-u", target],
        ["fusermount3", "-u", "-z", target],
        ["fusermount", "-u", "-z", target],
        ["umount", "-l", target],
    ]
    for cmd in cmds:
        try:
            subprocess.run(cmd, capture_output=True, timeout=4)
        except Exception:
            pass
        if not is_onedrive_mounted(target):
            return True
    return not is_onedrive_mounted(target)


def unmount_all_onedrive_fuse(config: Optional[ConfigManager] = None, config_path: Optional[Path] = None) -> List[str]:
    """
    Unmounts all active and stale OneDrive FUSE mounts across the system:
    1. In-process _ACTIVE_FUSE_INSTANCES
    2. All fuse.onedrive-linux-fuse entries in /proc/mounts
    3. All mount paths and custom sync directories in config.json
    """
    targets: List[str] = []

    for inst in list(_ACTIVE_FUSE_INSTANCES):
        p = str(inst.mountpoint)
        if p not in targets:
            targets.append(p)

    for p in list_mounted_onedrive_fuse_paths():
        if p not in targets:
            targets.append(p)

    if config is not None:
        try:
            mp = str(config.mount_path)
            if mp not in targets:
                targets.append(mp)
            for acct in config.list_accounts():
                if acct.mount_path and acct.mount_path not in targets:
                    targets.append(acct.mount_path)
            for cdir in config.list_custom_sync_dirs():
                if cdir.local_dir_path and cdir.local_dir_path not in targets:
                    targets.append(cdir.local_dir_path)
        except Exception:
            pass
    elif config_path and Path(config_path).exists():
        try:
            raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
            if raw.get("mount_path"):
                targets.append(str(raw["mount_path"]))
            for acct in (raw.get("accounts") or {}).values():
                if acct.get("mount_path"):
                    targets.append(str(acct["mount_path"]))
            for cdir in raw.get("custom_sync_dirs") or []:
                if cdir.get("local_dir_path"):
                    targets.append(str(cdir["local_dir_path"]))
        except Exception:
            pass

    unmounted: List[str] = []
    for inst in list(_ACTIVE_FUSE_INSTANCES):
        p = str(inst.mountpoint)
        try:
            inst.unmount()
            if p not in unmounted:
                unmounted.append(p)
        except Exception:
            pass

    for t in targets:
        if is_onedrive_mounted(t) or is_stale_fuse_mount(t):
            if unmount_path_gracefully(t) and t not in unmounted:
                unmounted.append(t)

    return unmounted


def start_fuse_unmount_watchdog(config_path: Optional[Path] = None) -> None:
    """
    Starts a lightweight detached out-of-process pipe watchdog that monitors the
    current process's lifetime. If the main process exits for ANY reason (including
    SIGKILL / 'kill -9' via Task Manager), the kernel immediately closes the pipe
    and the watchdog gracefully unmounts all OneDrive FUSE mounts so folders never
    become invisible or stuck on a hold (ENOTCONN).
    """
    global _WATCHDOG_PIPE_WRITE_FD, _WATCHDOG_PROC
    with _WATCHDOG_LOCK:
        if _WATCHDOG_PIPE_WRITE_FD is not None:
            return
        read_fd, write_fd = os.pipe()
        os.set_inheritable(read_fd, True)
        os.set_inheritable(write_fd, False)
        cfg_str = str(config_path or (Path.home() / ".config/onedrive-linux/config.json"))
        watchdog_code = (
            "import os, sys, signal\n"
            "for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n"
            "    try: signal.signal(sig, signal.SIG_IGN)\n"
            "    except Exception: pass\n"
            "read_fd = int(sys.argv[1])\n"
            "cfg_path = sys.argv[2]\n"
            "try:\n"
            "    while os.read(read_fd, 64):\n"
            "        pass\n"
            "except Exception:\n"
            "    pass\n"
            "from pathlib import Path\n"
            "from onedrive_linux.fuse_fs import unmount_all_onedrive_fuse\n"
            "unmount_all_onedrive_fuse(config_path=Path(cfg_path))\n"
        )
        src_dir = str(Path(__file__).resolve().parent.parent)
        env = os.environ.copy()
        env["PYTHONPATH"] = f"{src_dir}:{env.get('PYTHONPATH', '')}"
        try:
            _WATCHDOG_PROC = subprocess.Popen(
                [sys.executable, "-c", watchdog_code, str(read_fd), cfg_str],
                pass_fds=(read_fd,),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            os.close(read_fd)
            _WATCHDOG_PIPE_WRITE_FD = write_fd
        except Exception:
            try:
                os.close(read_fd)
                os.close(write_fd)
            except OSError:
                pass


class OneDriveFuseFS:
    """
    Mounts a SyncEngine instance (either root '/' or any remote subfolder `root_rel_path`)
    as a Linux FUSE3 on-demand virtual filesystem.
    """

    def __init__(
        self,
        sync_engine: SyncEngine,
        mountpoint: Optional[Path] = None,
        root_rel_path: str = "/",
        account_id: Optional[str] = None,
    ):
        self.engine = sync_engine
        self.mountpoint = Path(os.path.abspath(os.path.expanduser(str(mountpoint or self.engine.config.mount_path))))
        self.root_rel_path = ConfigManager._norm_rel(root_rel_path)
        self.account_id = account_id
        self._lib_path = Path(__file__).resolve().parent / "libonedrive_fuse.so"
        self._lib: Optional[ctypes.CDLL] = None
        self._thread: Optional[threading.Thread] = None
        self._mounted = False

        # Keep callback references alive for the lifetime of the FUSE mount
        self._cb_getattr = CB_GETATTR(self._on_getattr)
        self._cb_readdir = CB_READDIR(self._on_readdir)
        self._cb_hydrate = CB_HYDRATE(self._on_hydrate)
        self._cb_flush = CB_FLUSH(self._on_flush)
        self._cb_mkdir = CB_MKDIR(self._on_mkdir)
        self._cb_unlink = CB_UNLINK(self._on_unlink)
        self._cb_rmdir = CB_RMDIR(self._on_rmdir)
        self._cb_rename = CB_RENAME(self._on_rename)
        self._cb_utimens = CB_UTIMENS(self._on_utimens)
        self._cb_getxattr = CB_GETXATTR(self._on_getxattr)

    def _effective_account_id(self) -> Optional[str]:
        if self.account_id:
            return self.account_id
        mnt_str = str(self.mountpoint)
        for acct in self.engine.config.list_accounts():
            if acct.mount_path and os.path.abspath(os.path.expanduser(acct.mount_path)) == mnt_str:
                return acct.account_id
        return None

    def _to_engine_rel(self, fuse_raw_path: bytes) -> str:
        rel = fuse_raw_path.decode("utf-8", errors="replace")
        if self.root_rel_path == "/":
            return ConfigManager._norm_rel(rel)
        if rel == "/" or not rel:
            return self.root_rel_path
        return ConfigManager._norm_rel(f"{self.root_rel_path.rstrip('/')}/{rel.lstrip('/')}")

    def _on_getattr(self, raw_path: bytes, is_dir_ptr, size_ptr, mtime_ptr) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            if raw_path == b"/" or rel_path == self.root_rel_path:
                is_dir_ptr[0] = 1
                size_ptr[0] = 4096
                mtime_ptr[0] = time.time()
                return 0
            node = self.engine.get_node(rel_path, account_id=self._effective_account_id())
            if node is None:
                return -errno.ENOENT
            is_dir_ptr[0] = 1 if node.is_folder else 0
            size = int(node.size)
            mtime = float(node.mtime)
            # Reflect live size and mtime from hydrated/staged local file while editing or autosaving
            if not node.is_folder and node.local_blob_path:
                try:
                    st = os.stat(node.local_blob_path)
                    size = int(st.st_size)
                    if st.st_mtime > mtime:
                        mtime = float(st.st_mtime)
                except OSError:
                    pass
            size_ptr[0] = size
            mtime_ptr[0] = mtime
            return 0
        except Exception:
            return -errno.EIO

    def _on_readdir(self, raw_path: bytes, out_buf, buf_size: int) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            acct_id = self._effective_account_id()
            children = self.engine.list_children(rel_path, account_id=acct_id)
            if not children:
                try:
                    children = self.engine.sync_folder_metadata(rel_path, recursive=False, account_id=acct_id)
                except Exception:
                    children = self.engine.list_children(rel_path, account_id=acct_id)

            joined = "\n".join(c.name for c in children if c.name).encode("utf-8")
            if len(joined) + 1 > buf_size:
                joined = joined[: buf_size - 1]
            ctypes.memmove(out_buf, joined, len(joined))
            out_buf[len(joined)] = b"\x00"
            return 0
        except Exception:
            return -errno.EIO

    def _on_hydrate(self, raw_path: bytes, create_if_missing: int, local_path_out, buf_size: int) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            acct_id = self._effective_account_id()
            if create_if_missing:
                from .sync_engine import VFSNode

                norm = ConfigManager._norm_rel(rel_path)
                existing = self.engine.get_node(norm, account_id=acct_id)
                if existing and existing.is_folder:
                    return -errno.EISDIR
                if existing and not existing.is_folder:
                    if existing.local_blob_path and Path(existing.local_blob_path).parent.exists():
                        local_path = Path(existing.local_blob_path)
                    else:
                        local_path = self.engine._blob_path_for(existing.drive_id, existing.item_id, existing.name)
                        local_path.parent.mkdir(parents=True, exist_ok=True)
                    local_path.write_bytes(b"")
                    self.engine.set_sync_status(
                        norm,
                        "local-temp" if self.engine._is_local_only_node(existing) else "syncing",
                        local_blob_path=str(local_path),
                        account_id=acct_id,
                    )
                else:
                    parent_rel = ConfigManager._norm_rel(str(Path(norm).parent))
                    parent_node = self.engine.get_node(parent_rel, account_id=acct_id)
                    if parent_node is None:
                        return -errno.ENOENT
                    if not parent_node.is_folder:
                        return -errno.ENOTDIR
                    leaf_name = Path(norm).name
                    staging_dir = self.engine.config.cache_dir / "staging"
                    staging_dir.mkdir(parents=True, exist_ok=True)
                    safe_leaf = "".join(c if c.isalnum() or c in "._-" else "_" for c in leaf_name) or "newfile"
                    unique_id = uuid.uuid4().hex[:12]
                    local_path = staging_dir / f"{unique_id}_{safe_leaf}"
                    local_path.write_bytes(b"")
                    is_temp = is_transient_editor_file(leaf_name)
                    provisional = VFSNode(
                        rel_path=norm,
                        parent_path=parent_rel,
                        name=leaf_name,
                        is_folder=False,
                        size=0,
                        mtime=time.time(),
                        drive_id=parent_node.drive_id,
                        item_id=f"local-temp-{unique_id}" if is_temp else f"staging-{unique_id}",
                        site_id=parent_node.site_id,
                        is_sharepoint_link=parent_node.is_sharepoint_link,
                        sync_status="local-temp" if is_temp else "syncing",
                        local_blob_path=str(local_path),
                        account_id=acct_id or "",
                    )
                    self.engine.upsert_node(provisional, account_id=acct_id)
            else:
                local_path = self.engine.ensure_hydrated(rel_path, account_id=acct_id)

            encoded = str(local_path).encode("utf-8")
            if len(encoded) + 1 > buf_size:
                return -errno.ENAMETOOLONG
            ctypes.memmove(local_path_out, encoded, len(encoded))
            local_path_out[len(encoded)] = b"\x00"
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except IsADirectoryError:
            return -errno.EISDIR
        except NotADirectoryError:
            return -errno.ENOTDIR
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_flush(self, raw_path: bytes, raw_local_path: bytes) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            local_path = Path(raw_local_path.decode("utf-8", errors="replace"))
            self.engine.create_or_update_local_file(
                rel_path,
                local_path,
                account_id=self._effective_account_id(),
                allow_deferred_retry=True,
            )
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_mkdir(self, raw_path: bytes) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            self.engine.create_remote_folder(rel_path, account_id=self._effective_account_id())
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except FileExistsError:
            return -errno.EEXIST
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_unlink(self, raw_path: bytes) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            self.engine.delete_path(rel_path, account_id=self._effective_account_id(), expect_dir=False)
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except IsADirectoryError:
            return -errno.EISDIR
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_rmdir(self, raw_path: bytes) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            self.engine.delete_path(rel_path, account_id=self._effective_account_id(), expect_dir=True)
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except NotADirectoryError:
            return -errno.ENOTDIR
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_rename(self, raw_old: bytes, raw_new: bytes, flags: int) -> int:
        try:
            old_rel = self._to_engine_rel(raw_old)
            new_rel = self._to_engine_rel(raw_new)
            self.engine.rename_path(
                old_rel,
                new_rel,
                flags=int(flags),
                account_id=self._effective_account_id(),
            )
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except FileExistsError:
            return -errno.EEXIST
        except NotADirectoryError:
            return -errno.ENOTDIR
        except IsADirectoryError:
            return -errno.EISDIR
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return -errno.EIO

    def _on_utimens(self, raw_path: bytes, mtime: float) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            self.engine.update_node_times(rel_path, float(mtime), account_id=self._effective_account_id())
            return 0
        except FileNotFoundError:
            return -errno.ENOENT
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception:
            return 0

    def _on_getxattr(self, raw_path: bytes, raw_name: bytes, val_out, buf_size: int) -> int:
        try:
            rel_path = self._to_engine_rel(raw_path)
            acct_id = self._effective_account_id()
            attr_name = raw_name.decode("utf-8", errors="replace")
            node = self.engine.get_node(rel_path, account_id=acct_id)
            if node is None:
                return -errno.ENOENT

            if attr_name == "user.onedrive.status":
                val = self.engine.get_status(rel_path, account_id=acct_id)
            elif attr_name == "user.onedrive.web_url":
                val = node.web_url
            elif attr_name == "user.onedrive.is_sharepoint":
                val = "1" if node.is_sharepoint_link else "0"
            elif attr_name == "user.onedrive.drive_id":
                val = node.drive_id
            else:
                return -errno.ENODATA

            encoded = val.encode("utf-8")
            if len(encoded) > buf_size:
                return -errno.ERANGE
            ctypes.memmove(val_out, encoded, len(encoded))
            return len(encoded)
        except Exception:
            return -errno.ENODATA

    def run_blocking(self, foreground: bool = True) -> int:
        if is_stale_fuse_mount(self.mountpoint) or (not self._mounted and is_onedrive_mounted(self.mountpoint)):
            unmount_path_gracefully(self.mountpoint)
        self.mountpoint.mkdir(parents=True, exist_ok=True)
        start_fuse_unmount_watchdog(self.engine.config.config_path)
        lib = ctypes.CDLL(str(self._lib_path))
        self._lib = lib
        lib.onedrive_fuse_run.argtypes = [
            ctypes.c_char_p,
            ctypes.c_int,
            CB_GETATTR,
            CB_READDIR,
            CB_HYDRATE,
            CB_FLUSH,
            CB_MKDIR,
            CB_UNLINK,
            CB_RMDIR,
            CB_RENAME,
            CB_UTIMENS,
            CB_GETXATTR,
            ctypes.c_char_p,
        ]
        lib.onedrive_fuse_run.restype = ctypes.c_int
        self._mounted = True
        if self not in _ACTIVE_FUSE_INSTANCES:
            _ACTIVE_FUSE_INSTANCES.append(self)
        try:
            return int(
                lib.onedrive_fuse_run(
                    str(self.mountpoint).encode("utf-8"),
                    1 if foreground else 0,
                    self._cb_getattr,
                    self._cb_readdir,
                    self._cb_hydrate,
                    self._cb_flush,
                    self._cb_mkdir,
                    self._cb_unlink,
                    self._cb_rmdir,
                    self._cb_rename,
                    self._cb_utimens,
                    self._cb_getxattr,
                    str(self.engine.config.cache_dir).encode("utf-8"),
                )
            )
        finally:
            self._mounted = False
            if self in _ACTIVE_FUSE_INSTANCES:
                _ACTIVE_FUSE_INSTANCES.remove(self)

    def start_in_background(self) -> None:
        if is_stale_fuse_mount(self.mountpoint):
            unmount_path_gracefully(self.mountpoint)
        if self._thread and self._thread.is_alive() and not is_stale_fuse_mount(self.mountpoint) and os.path.ismount(self.mountpoint):
            return
        if is_onedrive_mounted(self.mountpoint):
            unmount_path_gracefully(self.mountpoint)
        self.mountpoint.mkdir(parents=True, exist_ok=True)
        start_fuse_unmount_watchdog(self.engine.config.config_path)
        if self not in _ACTIVE_FUSE_INSTANCES:
            _ACTIVE_FUSE_INSTANCES.append(self)
        self._thread = threading.Thread(target=self.run_blocking, kwargs={"foreground": True}, daemon=True)
        self._thread.start()
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if not is_stale_fuse_mount(self.mountpoint) and os.path.ismount(self.mountpoint):
                break
            time.sleep(0.05)

    def unmount(self) -> None:
        unmount_path_gracefully(self.mountpoint)
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self._mounted = False
        if self in _ACTIVE_FUSE_INSTANCES:
            _ACTIVE_FUSE_INSTANCES.remove(self)
