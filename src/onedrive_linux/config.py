"""
Configuration persistence for OneDrive Linux Client.
Saves Personal & Business account credentials, Entra App IDs (1 per org with canonical name),
pinned full-sync folders, and embedded SharePoint site links to ~/.config/onedrive-linux/config.json.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import CANONICAL_ENTRA_APP_NAME

DEFAULT_PERSONAL_CLIENT_ID = "d50ca740-c83f-4d1b-b616-12c519384f0c"  # Public client enabled for Personal Microsoft Accounts (consumers)
BOOTSTRAP_GRAPH_CLIENT_ID = "14d82eec-204b-4c2f-b7e8-296a70dab67e"  # Microsoft Graph Command Line Tools (public client)
DEFAULT_REDIRECT_URI = "http://localhost:8400"


def get_default_config_dir() -> Path:
    env_dir = os.environ.get("ONEDRIVE_LINUX_CONFIG_DIR")
    if env_dir:
        return Path(os.path.abspath(os.path.expanduser(env_dir)))
    host_cfg_dir = Path.home() / ".config" / "onedrive-linux"
    flatpak_cfg = Path.home() / ".var/app/org.onedrive.LinuxClient/config/onedrive-linux/config.json"
    host_cfg = host_cfg_dir / "config.json"
    # Unify Flatpak and host config so both CLI and GUI share the exact same config.json
    if flatpak_cfg.exists():
        try:
            fp_data = json.loads(flatpak_cfg.read_text(encoding="utf-8"))
            if fp_data.get("accounts") or fp_data.get("organizations"):
                if not host_cfg.exists() or not json.loads(host_cfg.read_text(encoding="utf-8")).get("accounts"):
                    host_cfg_dir.mkdir(parents=True, exist_ok=True)
                    host_cfg.write_text(flatpak_cfg.read_text(encoding="utf-8"), encoding="utf-8")
                    os.chmod(host_cfg, 0o600)
        except Exception:
            pass
    return host_cfg_dir


def get_default_cache_dir() -> Path:
    env_dir = os.environ.get("ONEDRIVE_LINUX_CACHE_DIR")
    if env_dir:
        return Path(os.path.abspath(os.path.expanduser(env_dir)))
    return Path.home() / ".cache" / "onedrive-linux"


@dataclass
class EntraOrgAppConfig:
    tenant_id: str
    tenant_domain: str
    app_id: str  # Client ID (Application ID)
    object_id: str = ""
    app_name: str = CANONICAL_ENTRA_APP_NAME
    redirect_uri: str = DEFAULT_REDIRECT_URI
    scopes: List[str] = field(
        default_factory=lambda: [
            "User.Read",
            "Files.ReadWrite",
            "Files.ReadWrite.All",
            "offline_access",
        ]
    )
    created_or_verified_at: float = field(default_factory=time.time)


@dataclass
class AccountConfig:
    account_id: str
    account_type: str  # "personal" or "business"
    email: str
    display_name: str
    client_id: str
    tenant_id: str  # "consumers" for personal, or organization tenant GUID/domain
    app_name: str = CANONICAL_ENTRA_APP_NAME
    redirect_uri: str = DEFAULT_REDIRECT_URI
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0
    drive_id: str = ""
    mount_path: str = ""


@dataclass
class SharePointLinkConfig:
    name: str
    relative_path: str  # Path inside the mounted OneDrive where this SharePoint folder/file appears
    source_url: str
    site_id: str
    drive_id: str
    item_id: str
    web_url: str = ""
    is_folder: bool = True
    full_sync: bool = False
    account_id: str = ""


@dataclass
class CustomSyncDirConfig:
    remote_rel_path: str = "/"  # e.g. '/', '/Accounting SharePoint', '/Projects SharePoint', '/Designing'
    local_dir_path: str = ""    # e.g. '/home/user/Documents/Accounting'
    name: str = ""
    id: str = ""
    account_id: str = ""
    drive_id: str = ""
    item_id: str = "root"
    sync_mode: str = "on_demand"  # 'on_demand' (virtual FUSE / hydrate on open) or 'full_sync' (local folder mirror)
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.name:
            self.name = self.id or Path(self.local_dir_path).name or Path(self.remote_rel_path).name or "CustomSync"
        if not self.id:
            self.id = self.name


class ConfigManager:
    """Thread-safe configuration manager backed by JSON on disk."""

    def __init__(self, config_path: Optional[Path] = None, cache_dir: Optional[Path] = None):
        self._lock = threading.RLock()
        self.config_dir = config_path.parent if config_path else get_default_config_dir()
        self.config_path = config_path or (self.config_dir / "config.json")
        self.cache_dir = cache_dir or get_default_cache_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.data: Dict[str, Any] = self._default_data()
        self.load()

    def _default_data(self) -> Dict[str, Any]:
        default_mount = str(Path.home() / "OneDrive")
        return {
            "version": 1,
            "canonical_entra_app_name": CANONICAL_ENTRA_APP_NAME,
            "mount_path": default_mount,
            "sync_interval_seconds": 30,
            "on_demand_enabled": True,
            "active_account_id": None,
            "accounts": {},
            "organizations": {},  # keyed by tenant_id or domain -> EntraOrgAppConfig dict
            "pinned_folders": [],  # relative paths in OneDrive marked for Full Sync ("Always Keep on This Device")
            "pinned_files": [],  # relative file paths marked for Full Sync
            "sharepoint_links": [],  # list of SharePointLinkConfig dicts
            "custom_sync_dirs": [],  # list of CustomSyncDirConfig dicts for multiple custom directories
            "delta_links": {},  # keyed by drive_id -> deltaLink URL
        }

    def load(self) -> Dict[str, Any]:
        with self._lock:
            if self.config_path.exists():
                try:
                    loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                    merged = self._default_data()
                    merged.update(loaded)
                    # Enforce canonical Entra app name so every org uses the exact same app name
                    merged["canonical_entra_app_name"] = CANONICAL_ENTRA_APP_NAME
                    self.data = merged
                    if self._normalize_accounts_and_links():
                        self.save()
                except Exception:
                    self.data = self._default_data()
            else:
                self.data = self._default_data()
                self.save()
            return self.data

    def _default_mount_for_account(self, account: AccountConfig) -> str:
        is_host_default = self.config_dir == (Path.home() / ".config" / "onedrive-linux")
        if is_host_default:
            if account.account_type == "personal":
                personal_dir = Path.home() / "OneDrive - Personal"
                if personal_dir.exists():
                    return str(personal_dir)
            elif account.account_type == "business":
                for cand in sorted(Path.home().glob("OneDrive - *")):
                    if cand.is_dir() and cand.name != "OneDrive - Personal":
                        return str(cand)

        existing_mounts = {
            v.get("mount_path")
            for k, v in self.data.get("accounts", {}).items()
            if k != account.account_id and v.get("mount_path")
        }
        base_mount = str(self. data.get("mount_path") or (Path.home() / "OneDrive"))
        if base_mount in existing_mounts:
            suffix = "Personal" if account.account_type == "personal" else f"Business-{account.email.split('@')[-1]}"
            return f"{base_mount}-{suffix}"
        return base_mount

    def _infer_sharepoint_link_account_id(self, raw_link: Dict[str, Any]) -> str:
        existing_acct = raw_link.get("account_id", "")
        accounts = self.data.get("accounts", {})
        if existing_acct and existing_acct in accounts:
            return existing_acct
        drive_id = raw_link.get("drive_id", "")
        for k, v in accounts.items():
            if drive_id and v.get("drive_id") == drive_id:
                return k
        url = (raw_link.get("web_url") or raw_link.get("source_url") or "").lower()
        biz_accounts = [k for k, v in accounts.items() if v.get("account_type") == "business"]
        if biz_accounts and (".sharepoint.com" in url or len(accounts) > 1):
            return biz_accounts[0]
        active_id = self.data.get("active_account_id")
        if active_id and active_id in accounts:
            return active_id
        return next(iter(accounts.keys()), "")

    def _normalize_accounts_and_links(self) -> bool:
        changed = False
        accounts = self.data.get("accounts", {})
        if len(accounts) >= 2:
            mounts = [v.get("mount_path", "") for v in accounts.values()]
            if len(set(mounts)) < len(mounts):
                for k, v in accounts.items():
                    acct_obj = AccountConfig(**{f: v[f] for f in v if f in AccountConfig.__dataclass_fields__})
                    new_mnt = self._default_mount_for_account(acct_obj)
                    if new_mnt and v.get("mount_path") != new_mnt:
                        v["mount_path"] = new_mnt
                        changed = True
            active_id = self.data.get("active_account_id")
            if active_id and active_id in accounts and accounts[active_id].get("mount_path"):
                if self.data.get("mount_path") != accounts[active_id]["mount_path"]:
                    self.data["mount_path"] = accounts[active_id]["mount_path"]
                    changed = True

        for raw_link in self.data.get("sharepoint_links", []):
            inferred = self._infer_sharepoint_link_account_id(raw_link)
            if inferred and raw_link.get("account_id") != inferred:
                raw_link["account_id"] = inferred
                changed = True
        return changed

    def save(self) -> None:
        with self._lock:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            self.data["canonical_entra_app_name"] = CANONICAL_ENTRA_APP_NAME
            tmp_path = self.config_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            tmp_path.replace(self.config_path)

    @property
    def mount_path(self) -> Path:
        raw = self.data.get("mount_path") or str(Path.home() / "OneDrive")
        return Path(os.path.abspath(os.path.expanduser(str(raw))))

    @mount_path.setter
    def mount_path(self, value: str | Path) -> None:
        with self._lock:
            self.data["mount_path"] = os.path.abspath(os.path.expanduser(str(value)))
            self.save()

    def save_org_entra_app(self, org_app: EntraOrgAppConfig) -> None:
        """Saves the Entra App ID and metadata for an organization (forcing canonical name)."""
        with self._lock:
            org_app.app_name = CANONICAL_ENTRA_APP_NAME
            payload = asdict(org_app)
            if org_app.tenant_id:
                self.data["organizations"][org_app.tenant_id.lower()] = payload
            if org_app.tenant_domain:
                self.data["organizations"][org_app.tenant_domain.lower()] = payload
            self.save()

    def get_org_entra_app(self, tenant_key: str) -> Optional[EntraOrgAppConfig]:
        """Looks up a saved Entra App configuration by tenant ID or domain."""
        with self._lock:
            key = tenant_key.strip().lower()
            raw = self.data.get("organizations", {}).get(key)
            if raw:
                return EntraOrgAppConfig(**raw)
            for entry in self.data.get("organizations", {}).values():
                if entry.get("tenant_id", "").lower() == key or entry.get("tenant_domain", "").lower() == key:
                    return EntraOrgAppConfig(**entry)
            return None

    def save_account(self, account: AccountConfig, set_active: bool = True) -> None:
        with self._lock:
            account.app_name = CANONICAL_ENTRA_APP_NAME
            if not account.mount_path:
                account.mount_path = self._default_mount_for_account(account)
            self.data["accounts"][account.account_id] = asdict(account)
            if set_active or not self.data.get("active_account_id"):
                self.data["active_account_id"] = account.account_id
                if account.mount_path:
                    self.data["mount_path"] = account.mount_path
            self.save()

    upsert_account = save_account

    def set_active_account(self, account_id: str) -> None:
        with self._lock:
            if account_id in self.data.get("accounts", {}):
                self.data["active_account_id"] = account_id
                acct_mount = self.data["accounts"][account_id].get("mount_path")
                if acct_mount:
                    self.data["mount_path"] = acct_mount
                self.save()

    def get_account(self, account_id: str) -> Optional[AccountConfig]:
        with self._lock:
            raw = self.data.get("accounts", {}).get(account_id)
            return AccountConfig(**raw) if raw else None

    def get_account_for_drive(self, drive_id: Optional[str]) -> Optional[AccountConfig]:
        with self._lock:
            if drive_id:
                for raw in self.data.get("accounts", {}).values():
                    if raw.get("drive_id") == drive_id:
                        return AccountConfig(**raw)
                for link in self.data.get("sharepoint_links", []):
                    if link.get("drive_id") == drive_id and link.get("account_id"):
                        acct = self.get_account(link["account_id"])
                        if acct:
                            return acct
            return self.get_active_account()

    def remove_account(self, account_id: str) -> None:
        with self._lock:
            accounts = self.data.get("accounts", {})
            accounts.pop(account_id, None)
            if self.data.get("active_account_id") == account_id:
                self.data["active_account_id"] = next(iter(accounts.keys()), None)
            self.save()

    def get_active_account(self) -> Optional[AccountConfig]:
        with self._lock:
            active_id = self.data.get("active_account_id")
            accounts = self.data.get("accounts", {})
            if active_id and active_id in accounts:
                return AccountConfig(**accounts[active_id])
            if accounts:
                first_val = next(iter(accounts.values()))
                return AccountConfig(**first_val)
            return None

    def list_accounts(self) -> List[AccountConfig]:
        with self._lock:
            return [AccountConfig(**v) for v in self.data.get("accounts", {}).values()]

    @staticmethod
    def _norm_rel(rel_path: str) -> str:
        cleaned = "/" + rel_path.strip().strip("/")
        return "/" if cleaned == "/" else cleaned

    def pin_folder(self, rel_path: str) -> None:
        """Marks a folder for Full Sync ('Always Keep on This Device')."""
        with self._lock:
            norm = self._norm_rel(rel_path)
            folders: List[str] = self.data.setdefault("pinned_folders", [])
            if norm not in folders:
                folders.append(norm)
                self.save()

    def unpin_folder(self, rel_path: str) -> None:
        """Marks a folder as On-Demand ('Free Up Space')."""
        with self._lock:
            norm = self._norm_rel(rel_path)
            folders: List[str] = self.data.setdefault("pinned_folders", [])
            if norm in folders:
                folders.remove(norm)
                self.save()

    def is_folder_pinned(self, rel_path: str) -> bool:
        """Returns True if rel_path or any of its parent folders is marked for Full Sync."""
        with self._lock:
            norm = self._norm_rel(rel_path)
            for pinned in self.data.get("pinned_folders", []):
                if pinned == "/" or norm == pinned or norm.startswith(pinned.rstrip("/") + "/"):
                    return True
            return False

    def pin_file(self, rel_path: str) -> None:
        with self._lock:
            norm = self._norm_rel(rel_path)
            files: List[str] = self.data.setdefault("pinned_files", [])
            if norm not in files:
                files.append(norm)
                self.save()

    def unpin_file(self, rel_path: str) -> None:
        with self._lock:
            norm = self._norm_rel(rel_path)
            files: List[str] = self.data.setdefault("pinned_files", [])
            if norm in files:
                files.remove(norm)
                self.save()

    def is_path_pinned(self, rel_path: str) -> bool:
        with self._lock:
            norm = self._norm_rel(rel_path)
            if norm in self.data.get("pinned_files", []):
                return True
            return self.is_folder_pinned(norm)

    def add_sharepoint_link(self, link: SharePointLinkConfig) -> None:
        with self._lock:
            link.relative_path = self._norm_rel(link.relative_path)
            if not link.account_id:
                link.account_id = self._infer_sharepoint_link_account_id(asdict(link))
            links: List[Dict[str, Any]] = self.data.setdefault("sharepoint_links", [])
            links = [
                l
                for l in links
                if not (
                    l.get("relative_path") == link.relative_path
                    and (not l.get("account_id") or not link.account_id or l.get("account_id") == link.account_id)
                )
            ]
            links.append(asdict(link))
            self.data["sharepoint_links"] = links
            if link.full_sync:
                self.pin_folder(link.relative_path)
            self.save()

    def remove_sharepoint_link(self, relative_path: str, account_id: Optional[str] = None) -> None:
        with self._lock:
            norm = self._norm_rel(relative_path)
            links = self.data.get("sharepoint_links", [])
            self.data["sharepoint_links"] = [
                l
                for l in links
                if not (
                    l.get("relative_path") == norm
                    and (account_id is None or not l.get("account_id") or l.get("account_id") == account_id)
                )
            ]
            self.save()

    def list_sharepoint_links(self, account_id: Optional[str] = None) -> List[SharePointLinkConfig]:
        with self._lock:
            result = []
            for l in self.data.get("sharepoint_links", []):
                link_acct = l.get("account_id") or self._infer_sharepoint_link_account_id(l)
                if account_id and link_acct and link_acct != account_id:
                    continue
                allowed = {k: v for k, v in l.items() if k in SharePointLinkConfig.__dataclass_fields__}
                if link_acct:
                    allowed["account_id"] = link_acct
                result.append(SharePointLinkConfig(**allowed))
            return result

    def add_custom_sync_dir(self, sync_dir: CustomSyncDirConfig) -> None:
        with self._lock:
            sync_dir.remote_rel_path = self._norm_rel(sync_dir.remote_rel_path)
            sync_dir.local_dir_path = os.path.abspath(os.path.expanduser(sync_dir.local_dir_path))
            dirs: List[Dict[str, Any]] = self.data.setdefault("custom_sync_dirs", [])
            dirs = [
                d
                for d in dirs
                if d.get("id") != sync_dir.id and d.get("local_dir_path") != sync_dir.local_dir_path
            ]
            dirs.append(asdict(sync_dir))
            self.data["custom_sync_dirs"] = dirs
            self.save()

    def remove_custom_sync_dir(self, sync_dir_id_or_local_path: str) -> None:
        with self._lock:
            dirs = self.data.get("custom_sync_dirs", [])
            self.data["custom_sync_dirs"] = [
                d
                for d in dirs
                if d.get("id") != sync_dir_id_or_local_path and d.get("local_dir_path") != sync_dir_id_or_local_path
            ]
            self.save()

    def list_custom_sync_dirs(self, account_id: Optional[str] = None) -> List[CustomSyncDirConfig]:
        with self._lock:
            result = []
            for d in self.data.get("custom_sync_dirs", []):
                if account_id and d.get("account_id") and d.get("account_id") != account_id:
                    continue
                allowed = {k: v for k, v in d.items() if k in CustomSyncDirConfig.__dataclass_fields__}
                result.append(CustomSyncDirConfig(**allowed))
            return result

    def set_custom_sync_dir_mode(self, local_dir_path: str, sync_mode: str) -> Optional[CustomSyncDirConfig]:
        with self._lock:
            norm_local = os.path.abspath(os.path.expanduser(local_dir_path))
            updated: Optional[CustomSyncDirConfig] = None
            for d in self.data.get("custom_sync_dirs", []):
                if d.get("local_dir_path") == norm_local or d.get("id") == local_dir_path:
                    d["sync_mode"] = sync_mode
                    allowed = {k: v for k, v in d.items() if k in CustomSyncDirConfig.__dataclass_fields__}
                    updated = CustomSyncDirConfig(**allowed)
            if updated:
                self.save()
            return updated
