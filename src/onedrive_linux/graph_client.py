"""
Microsoft Graph API client for OneDrive (Personal & Business) and SharePoint Online sites.
Supports on-demand file hydration, resumable uploads, delta synchronization, and cross-site
SharePoint drive operations.
"""

from __future__ import annotations

import base64
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests

from .auth import EntraAuthManager
from .config import AccountConfig, ConfigManager

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"


def encode_sharing_url_to_token(sharing_url: str) -> str:
    """
    Encodes a SharePoint or OneDrive URL into Microsoft Graph's u! base64url shareId format
    for use with /shares/{shareId}/driveItem.
    """
    raw = sharing_url.strip().encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"u!{b64}"


class GraphClient:
    """Client for Microsoft Graph Drive, DriveItem, Delta, and SharePoint Site endpoints."""

    def __init__(
        self,
        config: ConfigManager,
        auth: Optional[EntraAuthManager] = None,
        session: Optional[requests.Session] = None,
    ):
        self.config = config
        self.session = session or requests.Session()
        self.auth = auth or EntraAuthManager(config=config, session=self.session)

    def _get_headers(
        self,
        account: Optional[AccountConfig] = None,
        drive_id: Optional[str] = None,
    ) -> Dict[str, str]:
        acct = account or (
            self.config.get_account_for_drive(drive_id)
            if drive_id
            else self.config.get_active_account()
        )
        if not acct:
            raise RuntimeError("No active OneDrive account configured. Please sign in first.")
        if acct.expires_at and acct.expires_at < time.time() + 60 and acct.refresh_token:
            acct = self.auth.refresh_access_token(acct)
        return {
            "Authorization": f"Bearer {acct.access_token}",
            "Accept": "application/json",
            "Prefer": "Include-Feature=AddToOneDrive",
        }

    def get_default_drive(self, account: Optional[AccountConfig] = None) -> Dict[str, Any]:
        resp = self.session.get(
            f"{GRAPH_BASE_URL}/me/drive",
            headers=self._get_headers(account=account),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def list_children(
        self,
        drive_id: Optional[str] = None,
        item_id: str = "root",
        account: Optional[AccountConfig] = None,
    ) -> List[Dict[str, Any]]:
        headers = self._get_headers(account=account, drive_id=drive_id)
        if drive_id:
            url = f"{GRAPH_BASE_URL}/drives/{drive_id}/items/{item_id}/children"
        else:
            url = (
                f"{GRAPH_BASE_URL}/me/drive/root/children"
                if item_id == "root"
                else f"{GRAPH_BASE_URL}/me/drive/items/{item_id}/children"
            )
        items: List[Dict[str, Any]] = []
        while url:
            resp = self.session.get(url, headers=headers, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            items.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
        return items

    def fetch_delta(
        self,
        drive_id: Optional[str] = None,
        delta_link: Optional[str] = None,
        account: Optional[AccountConfig] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Fetches incremental changes via Microsoft Graph delta query."""
        headers = self._get_headers(account=account, drive_id=drive_id)
        if delta_link:
            url = delta_link
        elif drive_id:
            url = f"{GRAPH_BASE_URL}/drives/{drive_id}/root/delta"
        else:
            url = f"{GRAPH_BASE_URL}/me/drive/root/delta"

        changes: List[Dict[str, Any]] = []
        new_delta_link: Optional[str] = None
        while url:
            resp = self.session.get(url, headers=headers, timeout=25)
            resp.raise_for_status()
            data = resp.json()
            changes.extend(data.get("value", []))
            new_delta_link = data.get("@odata.deltaLink") or new_delta_link
            url = data.get("@odata.nextLink")
        return changes, new_delta_link

    def download_item_to_path(
        self,
        drive_id: Optional[str],
        item_id: str,
        dest_path: Path,
        byte_range: Optional[Tuple[int, int]] = None,
        account: Optional[AccountConfig] = None,
    ) -> Path:
        """Hydrates a remote file from OneDrive or a linked SharePoint site into local cache."""
        headers = self._get_headers(account=account, drive_id=drive_id)
        if byte_range is not None:
            start, end = byte_range
            headers["Range"] = f"bytes={start}-{end}"

        if drive_id:
            url = f"{GRAPH_BASE_URL}/drives/{drive_id}/items/{item_id}/content"
        else:
            url = f"{GRAPH_BASE_URL}/me/drive/items/{item_id}/content"

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        with self.session.get(url, headers=headers, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        tmp_path.replace(dest_path)
        return dest_path

    def upload_file(
        self,
        drive_id: Optional[str],
        parent_id: str,
        filename: str,
        local_path: Path,
        account: Optional[AccountConfig] = None,
        existing_item_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Uploads a file to OneDrive or a linked SharePoint drive (simple PUT <= 4MB, session > 4MB)."""
        size = local_path.stat().st_size
        safe_name = urllib.parse.quote(filename, safe="")
        base = f"{GRAPH_BASE_URL}/drives/{drive_id}" if drive_id else f"{GRAPH_BASE_URL}/me/drive"
        use_item_id = bool(
            existing_item_id
            and not existing_item_id.startswith(("staging-", "local-"))
            and existing_item_id != "root"
        )

        if size <= 4 * 1024 * 1024:
            headers = self._get_headers(account=account, drive_id=drive_id)
            headers["Content-Type"] = "application/octet-stream"
            if use_item_id:
                url = f"{base}/items/{existing_item_id}/content"
                with open(local_path, "rb") as f:
                    resp = self.session.put(url, headers=headers, data=f, timeout=60)
                if resp.status_code != 404:
                    resp.raise_for_status()
                    return resp.json()
            url = f"{base}/items/{parent_id}:/{safe_name}:/content"
            with open(local_path, "rb") as f:
                resp = self.session.put(url, headers=headers, data=f, timeout=60)
            resp.raise_for_status()
            return resp.json()

        # Resumable upload session for files > 4 MB
        headers = self._get_headers(account=account, drive_id=drive_id)
        headers["Content-Type"] = "application/json"
        sess_resp = None
        if use_item_id:
            session_url = f"{base}/items/{existing_item_id}/createUploadSession"
            sess_resp = self.session.post(
                session_url,
                headers=headers,
                json={"item": {"@microsoft.graph.conflictBehavior": "replace", "name": filename}},
                timeout=20,
            )
            if sess_resp.status_code == 404:
                sess_resp = None
        if sess_resp is None:
            session_url = f"{base}/items/{parent_id}:/{safe_name}:/createUploadSession"
            sess_resp = self.session.post(
                session_url,
                headers=headers,
                json={"item": {"@microsoft.graph.conflictBehavior": "replace", "name": filename}},
                timeout=20,
            )
        sess_resp.raise_for_status()
        upload_url = sess_resp.json()["uploadUrl"]

        chunk_size = 5 * 1024 * 1024  # 5 MiB (multiple of 320 KiB)
        offset = 0
        last_body: Dict[str, Any] = {}
        with open(local_path, "rb") as f:
            while offset < size:
                data = f.read(chunk_size)
                end = offset + len(data) - 1
                chunk_headers = {
                    "Content-Length": str(len(data)),
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                }
                put_resp = self.session.put(upload_url, headers=chunk_headers, data=data, timeout=120)
                put_resp.raise_for_status()
                if put_resp.content:
                    last_body = put_resp.json()
                offset += len(data)
        return last_body

    def rename_or_move_item(
        self,
        drive_id: Optional[str],
        item_id: str,
        new_name: str,
        new_parent_id: Optional[str] = None,
        account: Optional[AccountConfig] = None,
    ) -> Dict[str, Any]:
        """Renames and/or moves an existing file or folder via Microsoft Graph PATCH /items/{id}."""
        headers = self._get_headers(account=account, drive_id=drive_id)
        headers["Content-Type"] = "application/json"
        base = f"{GRAPH_BASE_URL}/drives/{drive_id}" if drive_id else f"{GRAPH_BASE_URL}/me/drive"
        payload: Dict[str, Any] = {"name": new_name}
        if new_parent_id:
            payload["parentReference"] = {"id": new_parent_id}
        resp = self.session.patch(
            f"{base}/items/{item_id}",
            headers=headers,
            json=payload,
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def create_folder(
        self,
        drive_id: Optional[str],
        parent_id: str,
        folder_name: str,
        account: Optional[AccountConfig] = None,
    ) -> Dict[str, Any]:
        headers = self._get_headers(account=account, drive_id=drive_id)
        headers["Content-Type"] = "application/json"
        base = f"{GRAPH_BASE_URL}/drives/{drive_id}" if drive_id else f"{GRAPH_BASE_URL}/me/drive"
        resp = self.session.post(
            f"{base}/items/{parent_id}/children",
            headers=headers,
            json={
                "name": folder_name,
                "folder": {},
                "@microsoft.graph.conflictBehavior": "rename",
            },
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()

    def delete_item(
        self,
        drive_id: Optional[str],
        item_id: str,
        account: Optional[AccountConfig] = None,
    ) -> None:
        headers = self._get_headers(account=account, drive_id=drive_id)
        base = f"{GRAPH_BASE_URL}/drives/{drive_id}" if drive_id else f"{GRAPH_BASE_URL}/me/drive"
        resp = self.session.delete(f"{base}/items/{item_id}", headers=headers, timeout=20)
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    def resolve_sharepoint_url(
        self,
        sharepoint_url: str,
        account: Optional[AccountConfig] = None,
    ) -> Dict[str, Any]:
        """
        Resolves an embedded SharePoint link pointing to another SharePoint site into a
        canonical target dictionary containing {site_id, drive_id, item_id, name, web_url, is_folder}.
        Tries Microsoft Graph /shares/{shareId}/driveItem first, and falls back to /sites/{host}:{site_path}.
        """
        headers = self._get_headers(account=account)
        share_token = encode_sharing_url_to_token(sharepoint_url)
        share_endpoint = f"{GRAPH_BASE_URL}/shares/{share_token}/driveItem"
        resp = self.session.get(share_endpoint, headers=headers, timeout=20)
        if resp.status_code == 200:
            item = resp.json()
            remote = item.get("remoteItem", item)
            parent_ref = remote.get("parentReference", item.get("parentReference", {}))
            return {
                "name": item.get("name") or remote.get("name") or "SharePointFolder",
                "site_id": parent_ref.get("siteId", ""),
                "drive_id": parent_ref.get("driveId", ""),
                "item_id": remote.get("id") or item.get("id") or "root",
                "web_url": item.get("webUrl") or sharepoint_url,
                "is_folder": "folder" in remote or "folder" in item,
            }

        # Fallback: parse https://<hostname>/sites/<site_name>[/Shared Documents/<subpath>]
        parsed = urllib.parse.urlparse(sharepoint_url.strip())
        hostname = parsed.netloc
        path_parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
        if len(path_parts) >= 2 and path_parts[0].lower() in ("sites", "teams"):
            site_rel = f"/{path_parts[0]}/{path_parts[1]}"
            site_resp = self.session.get(
                f"{GRAPH_BASE_URL}/sites/{hostname}:{site_rel}",
                headers=headers,
                timeout=20,
            )
            site_resp.raise_for_status()
            site_data = site_resp.json()
            site_id = site_data["id"]

            drive_resp = self.session.get(
                f"{GRAPH_BASE_URL}/sites/{site_id}/drive",
                headers=headers,
                timeout=20,
            )
            drive_resp.raise_for_status()
            drive_data = drive_resp.json()
            drive_id = drive_data["id"]

            # Check if there is a subpath inside Shared Documents / Documents
            remaining = path_parts[2:]
            if remaining and remaining[0].lower() in ("shared documents", "documents"):
                remaining = remaining[1:]
            if remaining:
                subpath = "/".join(urllib.parse.quote(p) for p in remaining)
                item_resp = self.session.get(
                    f"{GRAPH_BASE_URL}/drives/{drive_id}/root:/{subpath}",
                    headers=headers,
                    timeout=20,
                )
                if item_resp.status_code == 200:
                    item_data = item_resp.json()
                    return {
                        "name": item_data.get("name") or remaining[-1],
                        "site_id": site_id,
                        "drive_id": drive_id,
                        "item_id": item_data["id"],
                        "web_url": item_data.get("webUrl") or sharepoint_url,
                        "is_folder": "folder" in item_data,
                    }

            return {
                "name": site_data.get("displayName") or path_parts[1],
                "site_id": site_id,
                "drive_id": drive_id,
                "item_id": "root",
                "web_url": site_data.get("webUrl") or sharepoint_url,
                "is_folder": True,
            }

        resp.raise_for_status()
        raise RuntimeError(f"Unable to resolve SharePoint URL: {sharepoint_url}")
