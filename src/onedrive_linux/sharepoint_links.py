"""
Embedded SharePoint Link Resolver & Cross-Site Shortcut Handler.
Supports:
1. OneDrive Graph `remoteItem` shortcuts ('Add shortcut to My files' pointing to another SharePoint site).
2. Embedded `.url` / `.onedrive-link` / `.webloc` shortcut files inside OneDrive folders pointing to
   `https://<tenant>.sharepoint.com/sites/<OtherSite>/...`.
3. User-configured SharePoint site links mounted at any virtual folder path in OneDrive.
"""

from __future__ import annotations

import configparser
import re
import urllib.parse
from typing import Any, Dict, Optional

from .config import ConfigManager, SharePointLinkConfig
from .graph_client import GraphClient

SHAREPOINT_URL_RE = re.compile(
    r"https://[a-zA-Z0-9.-]+\.sharepoint\.com/(?:sites|teams|:[a-z]:)/[^\s\"'<>]+",
    re.IGNORECASE,
)


def parse_internet_shortcut_url(content: str) -> Optional[str]:
    """
    Extracts target URL from a Windows `.url` InternetShortcut file, `.onedrive-link`,
    or macOS `.webloc` XML/plist file, if it points to another SharePoint site/library/folder.
    Ignores internal OneNote SkySyncRedir.aspx redirect stubs.
    """
    text = content.strip()
    if "skysyncredir.aspx" in text.lower() or "onenote" in text.lower():
        return None
    # Try INI-style [InternetShortcut] URL=...
    if "[internetshortcut]" in text.lower() or text.lower().startswith("url="):
        for line in text.splitlines():
            line_s = line.strip()
            if line_s.lower().startswith("url="):
                candidate = line_s.split("=", 1)[1].strip()
                if "sharepoint.com" in candidate.lower() and "/_layouts/" not in candidate.lower():
                    return candidate

    # Fallback regex search for SharePoint site links
    match = SHAREPOINT_URL_RE.search(text)
    if match:
        candidate = match.group(0)
        if "/_layouts/" not in candidate.lower():
            return candidate
    return None


def extract_remote_item_shortcut(drive_item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Checks if a Graph DriveItem is a cross-site SharePoint shortcut (`remoteItem` facet)
    and returns normalized target metadata pointing to the remote SharePoint site's drive & item.
    """
    remote = drive_item.get("remoteItem")
    if not remote:
        return None
    parent_ref = remote.get("parentReference", {})
    sp_ids = remote.get("sharepointIds", {}) or drive_item.get("sharepointIds", {})
    remote_drive_id = parent_ref.get("driveId")
    remote_item_id = remote.get("id")
    if not remote_drive_id or not remote_item_id:
        return None
    site_id = parent_ref.get("siteId") or sp_ids.get("siteId") or ""
    web_url = (
        remote.get("webUrl")
        or sp_ids.get("siteUrl")
        or drive_item.get("webUrl")
        or ""
    )
    return {
        "name": drive_item.get("name") or remote.get("name") or "SharePointShortcut",
        "site_id": site_id,
        "drive_id": remote_drive_id,
        "item_id": remote_item_id,
        "web_url": web_url,
        "is_folder": ("folder" in remote) or ("folder" in drive_item),
        "size": int(remote.get("size") or drive_item.get("size") or 0),
    }


class SharePointLinkManager:
    """Manages embedded SharePoint links pointing to other SharePoint sites."""

    def __init__(self, config: ConfigManager, graph: GraphClient):
        self.config = config
        self.graph = graph

    def register_sharepoint_url_link(
        self,
        sharepoint_url: str,
        mount_relative_path: Optional[str] = None,
        full_sync: bool = False,
        account_id: Optional[str] = None,
    ) -> SharePointLinkConfig:
        """
        Resolves a SharePoint URL pointing to another site, registers it in config.json,
        and returns the SharePointLinkConfig.
        """
        acct = self.config.get_account(account_id) if account_id else self.config.get_active_account()
        resolved = self.graph.resolve_sharepoint_url(sharepoint_url, account=acct)
        name = resolved["name"]
        rel_path = mount_relative_path or f"/{name}"
        if not rel_path.startswith("/"):
            rel_path = "/" + rel_path

        resolved_acct_id = account_id or (acct.account_id if acct else "")
        link_cfg = SharePointLinkConfig(
            name=name,
            relative_path=rel_path,
            source_url=sharepoint_url,
            site_id=resolved.get("site_id", ""),
            drive_id=resolved["drive_id"],
            item_id=resolved["item_id"],
            web_url=resolved.get("web_url", sharepoint_url),
            is_folder=bool(resolved.get("is_folder", True)),
            full_sync=full_sync,
            account_id=resolved_acct_id,
        )
        self.config.add_sharepoint_link(link_cfg)
        return link_cfg

    def inspect_and_convert_shortcut_file(
        self,
        rel_parent_path: str,
        filename: str,
        file_content: str,
        full_sync: bool = False,
        account_id: Optional[str] = None,
    ) -> Optional[SharePointLinkConfig]:
        """
        Inspects a `.url` / `.onedrive-link` file inside OneDrive. If it contains an embedded
        SharePoint link pointing to another site, resolves and registers it as a virtual folder/file.
        """
        url = parse_internet_shortcut_url(file_content)
        if not url:
            return None
        stem = filename
        for ext in (".url", ".onedrive-link", ".webloc"):
            if stem.lower().endswith(ext):
                stem = stem[: -len(ext)]
                break
        parent = rel_parent_path.rstrip("/")
        target_rel_path = f"{parent}/{stem}" if parent else f"/{stem}"
        return self.register_sharepoint_url_link(
            sharepoint_url=url,
            mount_relative_path=target_rel_path,
            full_sync=full_sync,
            account_id=account_id,
        )
