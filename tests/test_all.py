#!/usr/bin/env python3
"""
Comprehensive End-to-End Test Suite for OneDrive for Linux:
1. OneDriveSetup.exe resource & official icon extraction
2. Personal & Business account sign-in + Single-Per-Org Entra App ('OneDrive-Linux-Flatpak-Sync')
   deduplication, user prompt, and config.json persistence
3. Embedded SharePoint links pointing to another site (remoteItem, .url shortcuts, direct SharePoint URLs)
4. On-Demand file hydration + Full Folder Sync ('Always Keep on This Device') + Dehydration ('Free Up Space')
5. Live FUSE3 filesystem mount, on-the-fly file hydration, file creation/upload, and Dolphin xattr overlay status
6. Compiled KF6 Dolphin C++ plugins verification
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from onedrive_linux import CANONICAL_ENTRA_APP_NAME
from onedrive_linux.auth import EntraAuthManager
from onedrive_linux.config import ConfigManager
from onedrive_linux.dbus_service import OneDriveDBusBridge
from onedrive_linux.fuse_fs import OneDriveFuseFS
from onedrive_linux.graph_client import GraphClient, encode_sharing_url_to_token
from onedrive_linux.sharepoint_links import (
    extract_remote_item_shortcut,
    parse_internet_shortcut_url,
)
from onedrive_linux.sync_engine import SyncEngine


class FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Optional[Dict[str, Any]] = None, content: bytes = b""):
        self.status_code = status_code
        self._json = json_data or {}
        self.content = content or (json.dumps(self._json).encode("utf-8") if json_data is not None else b"")

    def json(self) -> Dict[str, Any]:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self._json}")

    def iter_content(self, chunk_size: int = 65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class MockGraphSession:
    """Simulates Microsoft Entra ID & Microsoft Graph API for OneDrive and cross-site SharePoint."""

    def __init__(self):
        self.created_entra_apps: List[Dict[str, Any]] = []
        self.uploaded_files: Dict[str, bytes] = {}
        self.patched_items: List[Tuple[str, Dict[str, Any]]] = []
        self.deleted_items: List[str] = []
        self.fail_next_put = False
        self.file_contents: Dict[Tuple[str, str], bytes] = {
            ("drive-main-1", "file-readme"): b"Hello from On-Demand OneDrive File!\n",
            ("drive-main-1", "file-budget"): b"Q4 Financial Budget Data 2026\n",
            (
                "drive-main-1",
                "file-sp-url",
            ): b"[InternetShortcut]\nURL=https://contoso.sharepoint.com/sites/MarketingHub/Shared%20Documents/Campaigns\n",
            ("drive-sp-eng", "sp-arch-doc"): b"SharePoint Cross-Site Architecture Specification v2.0\n",
            ("drive-sp-mkt", "sp-campaign-plan"): b"SharePoint Marketing Campaign Plan 2026\n",
        }

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, str]] = None, stream: bool = False, timeout: int = 20):
        # 1. OpenID tenant discovery
        if ".well-known/openid-configuration" in url:
            return FakeResponse(200, {"issuer": "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/v2.0"})

        # 2. Entra App lookup
        if url.endswith("/v1.0/applications"):
            flt = (params or {}).get("$filter", "")
            matching = [a for a in self.created_entra_apps if f"'{a['displayName']}'" in flt]
            return FakeResponse(200, {"value": matching})

        if url.endswith("/v1.0/servicePrincipals"):
            return FakeResponse(200, {"value": []})

        # 3. User profile & default drive
        if url.endswith("/v1.0/me"):
            return FakeResponse(
                200,
                {
                    "id": "user-guid-123",
                    "displayName": "Alex Contoso",
                    "mail": "alex@contoso.com",
                    "userPrincipalName": "alex@contoso.com",
                },
            )
        if url.endswith("/v1.0/me/drive"):
            return FakeResponse(200, {"id": "drive-main-1", "driveType": "business"})

        # 4. SharePoint /shares/{token}/driveItem resolution
        if "/v1.0/shares/" in url and url.endswith("/driveItem"):
            return FakeResponse(
                200,
                {
                    "id": "folder-campaigns",
                    "name": "MarketingCampaigns",
                    "webUrl": "https://contoso.sharepoint.com/sites/MarketingHub/Shared%20Documents/Campaigns",
                    "folder": {"childCount": 1},
                    "parentReference": {
                        "siteId": "contoso.sharepoint.com,site-mkt-1,web-mkt-1",
                        "driveId": "drive-sp-mkt",
                    },
                },
            )

        # 5. Root children of primary OneDrive
        if url.endswith("/me/drive/root/children") or url.endswith("/drives/drive-main-1/items/root/children"):
            return FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": "file-readme",
                            "name": "Readme.txt",
                            "size": len(self.file_contents[("drive-main-1", "file-readme")]),
                            "lastModifiedDateTime": "2026-10-20T12:00:00Z",
                            "webUrl": "https://contoso-my.sharepoint.com/personal/alex/Documents/Readme.txt",
                            "eTag": "etag-readme-1",
                            "parentReference": {"driveId": "drive-main-1"},
                        },
                        {
                            "id": "folder-projects",
                            "name": "Projects",
                            "folder": {"childCount": 1},
                            "lastModifiedDateTime": "2026-10-21T12:00:00Z",
                            "webUrl": "https://contoso-my.sharepoint.com/personal/alex/Documents/Projects",
                            "eTag": "etag-projects-1",
                            "parentReference": {"driveId": "drive-main-1"},
                        },
                        {
                            "id": "shortcut-eng",
                            "name": "EngineeringSiteShortcut",
                            "lastModifiedDateTime": "2026-10-22T12:00:00Z",
                            "webUrl": "https://contoso.sharepoint.com/sites/Engineering/Shared%20Documents",
                            "remoteItem": {
                                "id": "eng-root-folder",
                                "name": "EngineeringSiteShortcut",
                                "folder": {"childCount": 1},
                                "webUrl": "https://contoso.sharepoint.com/sites/Engineering/Shared%20Documents",
                                "parentReference": {
                                    "siteId": "contoso.sharepoint.com,site-eng-1,web-eng-1",
                                    "driveId": "drive-sp-eng",
                                },
                            },
                        },
                        {
                            "id": "file-sp-url",
                            "name": "MarketingPortal.url",
                            "size": len(self.file_contents[("drive-main-1", "file-sp-url")]),
                            "lastModifiedDateTime": "2026-10-22T15:00:00Z",
                            "webUrl": "https://contoso-my.sharepoint.com/personal/alex/Documents/MarketingPortal.url",
                            "eTag": "etag-sp-url",
                            "parentReference": {"driveId": "drive-main-1"},
                        },
                    ]
                },
            )

        # 5b. Root children of Personal OneDrive (drive-personal-1)
        if url.endswith("/drives/drive-personal-1/items/root/children"):
            return FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": "folder-photos-pers",
                            "name": "Photos_Personal",
                            "folder": {"childCount": 3},
                            "lastModifiedDateTime": "2026-10-20T12:00:00Z",
                            "webUrl": "https://onedrive.live.com/Photos_Personal",
                            "eTag": "etag-photos-pers",
                            "parentReference": {"driveId": "drive-personal-1"},
                        },
                    ]
                },
            )

        # 6. Children of /Projects folder
        if url.endswith("/drives/drive-main-1/items/folder-projects/children"):
            return FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": "file-budget",
                            "name": "Budget2026.csv",
                            "size": len(self.file_contents[("drive-main-1", "file-budget")]),
                            "lastModifiedDateTime": "2026-10-21T14:30:00Z",
                            "webUrl": "https://contoso-my.sharepoint.com/personal/alex/Documents/Projects/Budget2026.csv",
                            "eTag": "etag-budget-1",
                            "parentReference": {"driveId": "drive-main-1"},
                        }
                    ]
                },
            )

        # 7. Children of SharePoint Engineering Site (remoteItem shortcut)
        if url.endswith("/drives/drive-sp-eng/items/eng-root-folder/children"):
            return FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": "sp-arch-doc",
                            "name": "ArchitectureSpec.md",
                            "size": len(self.file_contents[("drive-sp-eng", "sp-arch-doc")]),
                            "lastModifiedDateTime": "2026-10-22T16:00:00Z",
                            "webUrl": "https://contoso.sharepoint.com/sites/Engineering/Shared%20Documents/ArchitectureSpec.md",
                            "eTag": "etag-arch-1",
                            "parentReference": {
                                "driveId": "drive-sp-eng",
                                "siteId": "contoso.sharepoint.com,site-eng-1,web-eng-1",
                            },
                        }
                    ]
                },
            )

        # 8. Children of SharePoint Marketing Site (from embedded .url link)
        if url.endswith("/drives/drive-sp-mkt/items/folder-campaigns/children"):
            return FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": "sp-campaign-plan",
                            "name": "CampaignPlan2026.txt",
                            "size": len(self.file_contents[("drive-sp-mkt", "sp-campaign-plan")]),
                            "lastModifiedDateTime": "2026-10-23T09:00:00Z",
                            "webUrl": "https://contoso.sharepoint.com/sites/MarketingHub/Shared%20Documents/Campaigns/CampaignPlan2026.txt",
                            "eTag": "etag-camp-1",
                            "parentReference": {
                                "driveId": "drive-sp-mkt",
                                "siteId": "contoso.sharepoint.com,site-mkt-1,web-mkt-1",
                            },
                        }
                    ]
                },
            )

        # 9. File content download (on-demand hydration)
        if url.endswith("/content"):
            for (d_id, i_id), payload in self.file_contents.items():
                if f"/drives/{d_id}/items/{i_id}/content" in url or f"/me/drive/items/{i_id}/content" in url:
                    return FakeResponse(200, content=payload)

        return FakeResponse(404, {"error": f"Unhandled GET {url}"})

    def post(self, url: str, headers: Optional[Dict[str, str]] = None, json: Optional[Dict[str, Any]] = None, data: Any = None, timeout: int = 20):
        if url.endswith("/v1.0/applications"):
            app_obj = {
                "id": f"obj-{len(self.created_entra_apps) + 1}",
                "appId": "99999999-aaaa-bbbb-cccc-dddddddddddd",
                "displayName": json["displayName"],
            }
            self.created_entra_apps.append(app_obj)
            return FakeResponse(201, app_obj)

        if url.endswith("/v1.0/servicePrincipals"):
            return FakeResponse(201, {"id": "sp-1", "appId": json.get("appId")})

        if url.endswith("/children") and json and "folder" in json:
            return FakeResponse(
                201,
                {
                    "id": f"folder-{json['name']}",
                    "name": json["name"],
                    "folder": {"childCount": 0},
                    "lastModifiedDateTime": "2026-11-06T10:00:00Z",
                    "webUrl": f"https://contoso-my.sharepoint.com/personal/alex/Documents/{json['name']}",
                },
            )

        return FakeResponse(404, {"error": f"Unhandled POST {url}"})

    def patch(self, url: str, headers: Optional[Dict[str, str]] = None, json: Optional[Dict[str, Any]] = None, timeout: int = 20):
        payload = json or {}
        if "/items/" in url:
            item_id = url.split("/items/")[-1].split("/")[0]
            self.patched_items.append((item_id, payload))
            new_name = payload.get("name", item_id)
            return FakeResponse(
                200,
                {
                    "id": item_id,
                    "name": new_name,
                    "lastModifiedDateTime": "2026-11-06T10:10:00Z",
                    "webUrl": f"https://contoso-my.sharepoint.com/personal/alex/Documents/{new_name}",
                    "eTag": f"etag-renamed-{new_name}",
                },
            )
        return FakeResponse(204, {})

    def delete(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 20):
        if "/items/" in url:
            item_id = url.split("/items/")[-1].split("/")[0]
            self.deleted_items.append(item_id)
        return FakeResponse(204, {})

    def put(self, url: str, headers: Optional[Dict[str, str]] = None, data: Any = None, timeout: int = 60):
        if self.fail_next_put:
            self.fail_next_put = False
            return FakeResponse(423, {"error": {"code": "resourceLocked", "message": "File locked"}})
        body = data.read() if hasattr(data, "read") else (data or b"")
        if ":/content" in url:
            filename = url.split(":/")[-2]
            item_id = f"uploaded-{filename}"
            self.uploaded_files[filename] = body
        else:
            # Direct in-place update: /drives/{drive_id}/items/{item_id}/content
            item_id = url.split("/items/")[-1].split("/")[0]
            filename = item_id
            self.uploaded_files[item_id] = body
        self.file_contents[("drive-main-1", item_id)] = body
        return FakeResponse(
            200,
            {
                "id": item_id,
                "name": filename,
                "size": len(body),
                "lastModifiedDateTime": "2026-11-06T10:05:00Z",
                "webUrl": f"https://contoso-my.sharepoint.com/personal/alex/Documents/{filename}",
                "eTag": f"etag-{filename}-{len(body)}",
                "parentReference": {"driveId": "drive-main-1"},
            },
        )


class OneDriveLinuxTestSuite(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="onedrive_linux_test_"))
        self.config_path = self.tmp_dir / "config" / "config.json"
        self.cache_dir = self.tmp_dir / "cache"
        self.mount_dir = self.tmp_dir / "OneDriveMount"
        self.config = ConfigManager(config_path=self.config_path, cache_dir=self.cache_dir)
        self.config.mount_path = self.mount_dir
        self.mock_session = MockGraphSession()
        self.auth = EntraAuthManager(config=self.config, session=self.mock_session)
        self.graph = GraphClient(config=self.config, auth=self.auth, session=self.mock_session)
        self.engine = SyncEngine(config=self.config, graph=self.graph)
        self.dbus_bridge = OneDriveDBusBridge(engine=self.engine)

    def tearDown(self):
        self.engine.close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_extracted_assets_from_windows_exe(self):
        manifest_path = ROOT_DIR / "assets" / "icons" / "asset_manifest.json"
        self.assertTrue(manifest_path.exists(), "asset_manifest.json should exist")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["source_package"], "OneDriveSetup.exe")
        for key in (
            "onedrive-status-online-only.svg",
            "onedrive-status-hydrated.svg",
            "onedrive-status-pinned.svg",
            "onedrive-status-synced.svg",
            "onedrive-status-syncing.svg",
            "onedrive-sharepoint-shortcut.svg",
            "org.onedrive.LinuxClient.svg",
        ):
            self.assertIn(key, manifest["icons"])
            self.assertTrue(Path(manifest["icons"][key]).exists())

    def test_02_single_per_org_entra_app_creation_and_config_persistence(self):
        tenant_id, tenant_domain = self.auth.discover_tenant_id("alex@contoso.com")
        self.assertEqual(tenant_id, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(tenant_domain, "contoso.com")

        prompted = []

        def fake_prompt(domain: str, app_name: str):
            prompted.append((domain, app_name))
            return (True, None)

        # First user in org signs in -> prompts and creates 'OneDrive-Linux-Flatpak-Sync'
        org_app_1 = self.auth.ensure_single_org_entra_app(
            tenant_id=tenant_id,
            tenant_domain=tenant_domain,
            admin_access_token="fake-admin-token",
            prompt_create_callback=fake_prompt,
        )
        self.assertEqual(len(prompted), 1)
        self.assertEqual(prompted[0][1], CANONICAL_ENTRA_APP_NAME)
        self.assertEqual(org_app_1.app_name, CANONICAL_ENTRA_APP_NAME)
        self.assertEqual(org_app_1.app_id, "99999999-aaaa-bbbb-cccc-dddddddddddd")
        self.assertEqual(len(self.mock_session.created_entra_apps), 1)

        # Verify saved in config.json
        saved_json = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_json["canonical_entra_app_name"], CANONICAL_ENTRA_APP_NAME)
        self.assertIn("contoso.com", saved_json["organizations"])
        self.assertEqual(
            saved_json["organizations"]["contoso.com"]["app_id"],
            "99999999-aaaa-bbbb-cccc-dddddddddddd",
        )

        # Second user in the SAME org on a fresh machine (empty local config) queries Graph:
        # Graph finds the existing 'OneDrive-Linux-Flatpak-Sync' app and reuses it without creating a 2nd app!
        config2 = ConfigManager(config_path=self.tmp_dir / "config2" / "config.json", cache_dir=self.cache_dir)
        auth2 = EntraAuthManager(config=config2, session=self.mock_session)
        org_app_2 = auth2.ensure_single_org_entra_app(
            tenant_id=tenant_id,
            tenant_domain=tenant_domain,
            admin_access_token="fake-admin-token",
            prompt_create_callback=lambda _d, _n: self.fail("Should reuse existing org app without prompting!"),
        )
        # Third case: User selects Option 1 in GUI/CLI with admin_access_token=None
        # Verify acquire_bootstrap_admin_token is automatically triggered and provisions/reuses the app!
        config3 = ConfigManager(config_path=self.tmp_dir / "config3" / "config.json", cache_dir=self.cache_dir)
        auth3 = EntraAuthManager(config=config3, session=self.mock_session)
        auth3.acquire_bootstrap_admin_token = lambda tenant="organizations", login_hint=None, **kw: {
            "access_token": "bootstrap-admin-token-from-browser",
            "refresh_token": "bootstrap-refresh-token",
            "expires_at": time.time() + 3600,
        }
        org_app_3 = auth3.ensure_single_org_entra_app(
            tenant_id=tenant_id,
            tenant_domain=tenant_domain,
            admin_access_token=None,  # Option 1 with blank token field!
            prompt_create_callback=lambda _d, _n: (True, None),
            login_hint="alex@contoso.com",
        )
        self.assertEqual(org_app_3.app_id, org_app_1.app_id)
        self.assertEqual(org_app_3.app_name, CANONICAL_ENTRA_APP_NAME)
        self.assertEqual(len(self.mock_session.created_entra_apps), 1)

        # Verify all configured Graph permissions are strictly user-based Delegated Scopes
        from onedrive_linux.auth import DEFAULT_SCOPES, MS_GRAPH_DELEGATED_SCOPES

        for perm in MS_GRAPH_DELEGATED_SCOPES:
            self.assertEqual(perm["type"], "Scope", "Permissions must be Delegated (Scope), never Application (Role)")
            self.assertNotIn("Sites.ReadWrite.All", perm["name"])
            self.assertNotIn("Directory.", perm["name"])
        self.assertNotIn("Sites.ReadWrite.All", DEFAULT_SCOPES)
        self.assertNotIn("Directory.Read.All", DEFAULT_SCOPES)
        self.assertNotIn("Application.ReadWrite.All", DEFAULT_SCOPES)

    def test_03_on_demand_sync_full_folder_pinning_and_sharepoint_links(self):
        # Complete business sign-in and save account to config.json
        acct = self.auth.complete_sign_in_and_save(
            account_type="business",
            client_id="99999999-aaaa-bbbb-cccc-dddddddddddd",
            tenant_id="11111111-2222-3333-4444-555555555555",
            tenant_domain="contoso.com",
            tokens={"access_token": "valid-access-token", "refresh_token": "valid-refresh-token", "expires_in": 3600},
        )
        self.assertEqual(acct.email, "alex@contoso.com")

        # Sync root folder metadata (On-Demand mode)
        nodes = self.engine.sync_folder_metadata("/", recursive=False)
        rel_paths = {n.rel_path for n in nodes}
        self.assertIn("/Readme.txt", rel_paths)
        self.assertIn("/Projects", rel_paths)
        # Cross-site SharePoint shortcut via Graph remoteItem:
        self.assertIn("/EngineeringSiteShortcut", rel_paths)
        # Cross-site SharePoint folder automatically discovered from MarketingPortal.url:
        self.assertIn("/MarketingPortal", rel_paths)

        # Verify Readme.txt is 'online-only' (not downloaded yet!)
        readme_node = self.engine.get_node("/Readme.txt")
        self.assertIsNotNone(readme_node)
        self.assertEqual(readme_node.sync_status, "online-only")
        self.assertEqual(readme_node.local_blob_path, "")

        # Now hydrate /Readme.txt on-demand
        local_blob = self.engine.ensure_hydrated("/Readme.txt")
        self.assertTrue(local_blob.exists())
        self.assertEqual(local_blob.read_bytes(), b"Hello from On-Demand OneDrive File!\n")
        self.assertEqual(self.engine.get_status("/Readme.txt"), "hydrated")

        # Now test Full Folder Sync ('Always Keep on This Device') on /Projects
        self.engine.set_folder_full_sync("/Projects", enabled=True)
        self.assertEqual(self.engine.get_status("/Projects"), "pinned")
        self.assertEqual(self.engine.get_status("/Projects/Budget2026.csv"), "pinned")
        budget_node = self.engine.get_node("/Projects/Budget2026.csv")
        self.assertTrue(Path(budget_node.local_blob_path).exists())

        # Test Full Folder Sync on the embedded SharePoint site folder (/EngineeringSiteShortcut)
        self.engine.set_folder_full_sync("/EngineeringSiteShortcut", enabled=True)
        self.assertEqual(self.engine.get_status("/EngineeringSiteShortcut/ArchitectureSpec.md"), "pinned")
        arch_node = self.engine.get_node("/EngineeringSiteShortcut/ArchitectureSpec.md")
        self.assertTrue(arch_node.is_sharepoint_link)
        self.assertEqual(Path(arch_node.local_blob_path).read_bytes(), b"SharePoint Cross-Site Architecture Specification v2.0\n")

        # Test 'Free Up Space' (dehydration back to Online-Only)
        self.engine.set_folder_full_sync("/Projects", enabled=False)
        self.assertEqual(self.engine.get_status("/Projects/Budget2026.csv"), "online-only")

    def test_04_live_fuse3_mount_hydration_upload_and_dolphin_xattr(self):
        self.auth.complete_sign_in_and_save(
            account_type="personal",
            client_id="d5007a22-c903-4562-b014-31b26aadf8a1",
            tenant_id="consumers",
            tenant_domain="consumers",
            tokens={"access_token": "valid-token", "refresh_token": "valid-refresh", "expires_in": 3600},
        )
        self.engine.sync_folder_metadata("/", recursive=False)

        fuse_fs = OneDriveFuseFS(sync_engine=self.engine, mountpoint=self.mount_dir)
        fuse_fs.start_in_background()
        try:
            self.assertTrue(os.path.ismount(self.mount_dir), "FUSE3 filesystem should be mounted")

            entries = os.listdir(self.mount_dir)
            self.assertIn("Readme.txt", entries)
            self.assertIn("EngineeringSiteShortcut", entries)

            readme_mounted = self.mount_dir / "Readme.txt"
            # Before opening, check Dolphin xattr status -> 'online-only'
            status_before = os.getxattr(readme_mounted, "user.onedrive.status").decode("utf-8")
            self.assertEqual(status_before, "online-only")

            # Reading the file through the FUSE mount hydrates it on-the-fly!
            content = readme_mounted.read_bytes()
            self.assertEqual(content, b"Hello from On-Demand OneDrive File!\n")

            # After reading, Dolphin xattr status is automatically 'hydrated'!
            status_after = os.getxattr(readme_mounted, "user.onedrive.status").decode("utf-8")
            self.assertEqual(status_after, "hydrated")

            # Check SharePoint shortcut folder xattr
            sp_mounted = self.mount_dir / "EngineeringSiteShortcut"
            is_sp = os.getxattr(sp_mounted, "user.onedrive.is_sharepoint").decode("utf-8")
            self.assertEqual(is_sp, "1")

            # Traverse inside the linked SharePoint site via FUSE and read a remote SharePoint file on-demand!
            sp_entries = os.listdir(sp_mounted)
            self.assertIn("ArchitectureSpec.md", sp_entries)
            sp_file_bytes = (sp_mounted / "ArchitectureSpec.md").read_bytes()
            self.assertEqual(sp_file_bytes, b"SharePoint Cross-Site Architecture Specification v2.0\n")

            # Write a brand-new file into the FUSE mount -> uploads to Microsoft Graph!
            new_file = self.mount_dir / "LinuxCreatedNote.txt"
            new_file.write_bytes(b"Created directly inside FUSE mount on Linux!\n")
            self.assertIn("LinuxCreatedNote.txt", self.mock_session.uploaded_files)
            self.assertEqual(
                self.mock_session.uploaded_files["LinuxCreatedNote.txt"],
                b"Created directly inside FUSE mount on Linux!\n",
            )
        finally:
            fuse_fs.unmount()

    def test_05_dolphin_kf6_plugins_and_flatpak_bundle_built(self):
        overlay_so = ROOT_DIR / "src/dolphin_plugin/build/kf6/overlayicon/onedriveoverlayplugin.so"
        action_so = ROOT_DIR / "src/dolphin_plugin/build/kf6/kfileitemaction/onedriveitemactionplugin.so"
        bundled_overlay = ROOT_DIR / "src/onedrive_linux/plugins/onedriveoverlayplugin.so"
        bundled_action = ROOT_DIR / "src/onedrive_linux/plugins/onedriveitemactionplugin.so"
        flatpak_bundle = ROOT_DIR / "onedrive-linux.flatpak"
        self.assertTrue(overlay_so.exists(), "KF6 KOverlayIconPlugin .so must be built")
        self.assertTrue(action_so.exists(), "KF6 KAbstractFileItemActionPlugin .so must be built")
        self.assertTrue(bundled_overlay.exists(), "Bundled overlay plugin must exist inside package")
        self.assertTrue(bundled_action.exists(), "Bundled action plugin must exist inside package")
        self.assertTrue(flatpak_bundle.exists(), "onedrive-linux.flatpak bundle must be built")

    def test_06_dual_accounts_auto_sharepoint_shortcuts_and_custom_sync_dirs(self):
        from onedrive_linux.config import AccountConfig, CustomSyncDirConfig
        from onedrive_linux.dolphin_installer import (
            are_dolphin_plugins_installed,
            get_dolphin_status_report,
            install_dolphin_plugins,
        )

        # 1. Dual Account Support (Personal + Business simultaneously)
        personal_acct = AccountConfig(
            account_id="personal:alex@outlook.com",
            account_type="personal",
            display_name="Alex Personal",
            email="alex@outlook.com",
            tenant_id="consumers",
            client_id="d5007a22-c903-4562-b014-31b26aadf8a1",
            drive_id="drive-personal-1",
            access_token="token-personal-xyz",
            refresh_token="refresh-personal",
            expires_at=time.time() + 3600,
        )
        business_acct = AccountConfig(
            account_id="business:alex@contoso.com",
            account_type="business",
            display_name="Alex Business",
            email="alex@contoso.com",
            tenant_id="11111111-2222-3333-4444-555555555555",
            client_id="99999999-aaaa-bbbb-cccc-dddddddddddd",
            drive_id="drive-main-1",
            access_token="token-business-abc",
            refresh_token="refresh-business",
            expires_at=time.time() + 3600,
        )
        self.config.save_account(personal_acct)
        self.config.save_account(business_acct)

        self.assertEqual(len(self.config.list_accounts()), 2)
        self.assertEqual(self.config.get_account_for_drive("drive-personal-1").email, "alex@outlook.com")
        self.assertEqual(self.config.get_account_for_drive("drive-main-1").email, "alex@contoso.com")

        # Verify Graph headers include Prefer: Include-Feature=AddToOneDrive and route token by drive_id
        headers_personal = self.graph._get_headers(drive_id="drive-personal-1")
        self.assertEqual(headers_personal["Authorization"], "Bearer token-personal-xyz")
        self.assertEqual(headers_personal["Prefer"], "Include-Feature=AddToOneDrive")

        headers_business = self.graph._get_headers(drive_id="drive-main-1")
        self.assertEqual(headers_business["Authorization"], "Bearer token-business-abc")
        self.assertEqual(headers_business["Prefer"], "Include-Feature=AddToOneDrive")

        # Switch active account to business and auto-discover SharePoint shortcuts
        self.engine.switch_active_account("business:alex@contoso.com", sync_root=False)
        sp_links = self.engine.auto_discover_sharepoint_shortcuts(index_children=True)
        sp_paths = {s.relative_path for s in sp_links}
        self.assertIn("/EngineeringSiteShortcut", sp_paths)
        self.assertIn("/MarketingPortal", sp_paths)

        # 2. Multiple Custom Sync Directories (Default 'on_demand' + 'full_sync')
        custom_dir_1 = self.tmp_dir / "CustomProjectsOnDemand"
        custom_dir_2 = self.tmp_dir / "CustomEngineeringFullSync"

        # Default sync_mode is now 'on_demand'
        cfg_1 = CustomSyncDirConfig(
            name="ProjectsOnDemand",
            remote_rel_path="/Projects",
            local_dir_path=str(custom_dir_1),
            account_id="business:alex@contoso.com",
            drive_id="drive-main-1",
        )
        self.assertEqual(cfg_1.sync_mode, "on_demand")

        cfg_2 = CustomSyncDirConfig(
            name="EngineeringFullSync",
            remote_rel_path="/EngineeringSiteShortcut",
            local_dir_path=str(custom_dir_2),
            account_id="business:alex@contoso.com",
            drive_id="drive-sp-eng",
            sync_mode="full_sync",
        )
        self.config.add_custom_sync_dir(cfg_1)
        self.config.add_custom_sync_dir(cfg_2)
        self.assertEqual(len(self.config.list_custom_sync_dirs()), 2)

        results = self.engine.sync_all_custom_directories()
        self.assertIn(str(custom_dir_1), results)
        self.assertIn(str(custom_dir_2), results)

        # Verify custom_dir_1 is mounted in 'on_demand' mode (files start as 'online-only' and hydrate on open)
        self.assertTrue(os.path.ismount(custom_dir_1))
        self.assertEqual(
            os.getxattr(custom_dir_1 / "Budget2026.csv", "user.onedrive.status").decode("utf-8"),
            "online-only",
        )
        self.assertEqual((custom_dir_1 / "Budget2026.csv").read_bytes(), b"Q4 Financial Budget Data 2026\n")
        self.assertEqual(
            os.getxattr(custom_dir_1 / "Budget2026.csv", "user.onedrive.status").decode("utf-8"),
            "hydrated",
        )

        # Verify custom_dir_2 is synced in 'full_sync' mode (files pre-downloaded and pinned)
        self.assertTrue((custom_dir_2 / "ArchitectureSpec.md").exists())
        self.assertEqual(
            (custom_dir_2 / "ArchitectureSpec.md").read_bytes(),
            b"SharePoint Cross-Site Architecture Specification v2.0\n",
        )
        self.assertEqual(
            os.getxattr(custom_dir_2 / "ArchitectureSpec.md", "user.onedrive.status").decode("utf-8"),
            "pinned",
        )
        self.assertEqual(
            os.getxattr(custom_dir_2 / "ArchitectureSpec.md", "user.onedrive.is_sharepoint").decode("utf-8"),
            "1",
        )
        self.assertEqual(
            self.dbus_bridge.get_file_status(str(custom_dir_2 / "ArchitectureSpec.md")),
            "pinned",
        )

        # 3. Verify self-contained Dolphin plugin installer
        info = install_dolphin_plugins()
        self.assertTrue(info["overlay_installed"])
        self.assertTrue(info["action_installed"])
        self.assertTrue(are_dolphin_plugins_installed())
        self.assertIn("INSTALLED & ENABLED", get_dolphin_status_report())

    def test_07_personal_client_id_overlay_icon_single_instance_and_fuse_watchdog(self):
        from onedrive_linux.config import DEFAULT_PERSONAL_CLIENT_ID
        from onedrive_linux.dbus_service import get_overlays_for_status
        from onedrive_linux.dolphin_installer import ensure_logout_reboot_unmount_task_installed
        from onedrive_linux.fuse_fs import is_onedrive_mounted, unmount_all_onedrive_fuse

        # 1. Personal Account Client ID must be the consumer-enabled public client (never Azure CLI first-party 04b07795-...)
        self.assertEqual(DEFAULT_PERSONAL_CLIENT_ID, "d50ca740-c83f-4d1b-b616-12c519384f0c")
        self.assertNotEqual(DEFAULT_PERSONAL_CLIENT_ID, "04b07795-8ddb-461a-bbee-02f9e1bf7b46")

        # 2. Full sync ('pinned') overlay icons must use 'folder-cloud' (OneDrive cloud) in top-left, never 'emblem-important' ('!')
        pinned_overlays = get_overlays_for_status("pinned", is_sharepoint_link=True)
        self.assertIn("onedrive-status-pinned", pinned_overlays)
        self.assertIn("folder-cloud", pinned_overlays)
        self.assertNotIn("emblem-important", pinned_overlays)

        cpp_src = (ROOT_DIR / "src/dolphin_plugin/onedriveoverlayplugin.cpp").read_text(encoding="utf-8")
        self.assertNotIn("emblem-important", cpp_src)
        self.assertIn('icons << QStringLiteral("onedrive-status-pinned") << QStringLiteral("folder-cloud")', cpp_src)

        # 3. Logout / Reboot graceful FUSE unmount task installation (systemd + Plasma shutdown hook)
        task_info = ensure_logout_reboot_unmount_task_installed()
        self.assertTrue(task_info["systemd_service_installed"])
        self.assertTrue(Path(task_info["unmount_script"]).exists())
        self.assertTrue(Path(task_info["plasma_shutdown_script"]).exists())
        self.assertTrue(Path(task_info["systemd_service_path"]).exists())

        # 4. Graceful FUSE unmount (including paths with spaces & apostrophes) & strict per-account '/' isolation
        from onedrive_linux.config import AccountConfig

        biz_acct = AccountConfig(
            account_id="business:alex@contoso.com",
            account_type="business",
            display_name="Alex Business",
            email="alex@contoso.com",
            tenant_id="11111111-2222-3333-4444-555555555555",
            client_id="99999999-aaaa-bbbb-cccc-dddddddddddd",
            drive_id="drive-main-1",
            access_token="token-business-abc",
            refresh_token="refresh-business",
            expires_at=time.time() + 3600,
        )
        pers_acct = AccountConfig(
            account_id="personal:alex@outlook.com",
            account_type="personal",
            display_name="Alex Personal",
            email="alex@outlook.com",
            tenant_id="consumers",
            client_id=DEFAULT_PERSONAL_CLIENT_ID,
            drive_id="drive-personal-1",
            access_token="token-personal-xyz",
            refresh_token="refresh-personal",
            expires_at=time.time() + 3600,
        )
        self.config.save_account(biz_acct)
        self.config.save_account(pers_acct)

        self.engine.sync_folder_metadata("/", recursive=False, account_id=biz_acct.account_id)
        self.engine.sync_folder_metadata("/", recursive=False, account_id=pers_acct.account_id)

        biz_root_names = {n.name for n in self.engine.list_children("/", account_id=biz_acct.account_id)}
        pers_root_names = {n.name for n in self.engine.list_children("/", account_id=pers_acct.account_id)}
        self.assertIn("EngineeringSiteShortcut", biz_root_names)
        self.assertNotIn("Photos_Personal", biz_root_names)
        self.assertIn("Photos_Personal", pers_root_names)
        self.assertNotIn("EngineeringSiteShortcut", pers_root_names)

        spaced_mount = self.tmp_dir / "OneDrive - Contoso's Engineering Services"
        fuse_fs = OneDriveFuseFS(
            sync_engine=self.engine,
            mountpoint=spaced_mount,
            account_id=biz_acct.account_id,
        )
        fuse_fs.start_in_background()
        self.assertTrue(is_onedrive_mounted(spaced_mount))
        mounted_entries = set(os.listdir(spaced_mount))
        self.assertIn("EngineeringSiteShortcut", mounted_entries)
        self.assertNotIn("Photos_Personal", mounted_entries)
        unmounted = unmount_all_onedrive_fuse(self.config)
        self.assertIn(str(spaced_mount), unmounted)
        self.assertFalse(is_onedrive_mounted(spaced_mount))

    def test_08_on_demand_rename_atomic_autosave_and_editor_workflows(self):
        import ctypes
        import errno as errno_mod
        from onedrive_linux.sync_engine import is_transient_editor_file

        self.auth.complete_sign_in_and_save(
            account_type="business",
            client_id="99999999-aaaa-bbbb-cccc-dddddddddddd",
            tenant_id="11111111-2222-3333-4444-555555555555",
            tenant_domain="contoso.com",
            tokens={"access_token": "valid-access-token", "refresh_token": "valid-refresh-token", "expires_in": 3600},
        )
        self.engine.sync_folder_metadata("/", recursive=True)

        # 1. Verify transient lock/temp file detection
        for tmp_name in (".~lock.Report.docx#", "~$Report.docx", ".goutputstream-ABCDEF", "lu1234.tmp", ".notes.swp"):
            self.assertTrue(is_transient_editor_file(tmp_name), f"Expected transient: {tmp_name}")
        for real_name in ("Readme.txt", "Report.docx", "Budget2026.csv"):
            self.assertFalse(is_transient_editor_file(real_name), f"Expected real file: {real_name}")

        fuse_fs = OneDriveFuseFS(sync_engine=self.engine, mountpoint=self.mount_dir)

        # 2. Hydrate /Readme.txt, then simulate LibreOffice/OnlyOffice lock + atomic-rename autosave!
        blob = self.engine.ensure_hydrated("/Readme.txt")
        self.assertTrue(blob.exists())

        # Create lock file via FUSE callback -> stays local-only (never uploaded to Graph)
        buf = ctypes.create_string_buffer(4096)
        self.assertEqual(fuse_fs._on_hydrate(b"/.~lock.Readme.txt#", 1, buf, 4096), 0)
        lock_local = Path(buf.value.decode("utf-8"))
        lock_local.write_bytes(b"alex,host,07.12.2026,file:///tmp")
        self.assertEqual(fuse_fs._on_flush(b"/.~lock.Readme.txt#", buf.value), 0)
        self.assertNotIn(".~lock.Readme.txt#", self.mock_session.uploaded_files)

        # Create temp file via FUSE callback -> write updated content -> flush -> stays local-only
        tmp_buf = ctypes.create_string_buffer(4096)
        self.assertEqual(fuse_fs._on_hydrate(b"/lu9876.tmp", 1, tmp_buf, 4096), 0)
        tmp_local = Path(tmp_buf.value.decode("utf-8"))
        autosave_v1 = b"Autosaved v1 content from LibreOffice!\n"
        tmp_local.write_bytes(autosave_v1)

        # Verify _cb_getattr reports live written size even BEFORE flush!
        is_dir = ctypes.c_int(0)
        sz = ctypes.c_int64(0)
        mt = ctypes.c_double(0.0)
        self.assertEqual(
            fuse_fs._cb_getattr(b"/lu9876.tmp", ctypes.byref(is_dir), ctypes.byref(sz), ctypes.byref(mt)),
            0,
        )
        self.assertEqual(sz.value, len(autosave_v1))

        self.assertEqual(fuse_fs._on_flush(b"/lu9876.tmp", tmp_buf.value), 0)
        self.assertNotIn("lu9876.tmp", self.mock_session.uploaded_files)

        # Atomic save: rename /lu9876.tmp -> /Readme.txt (preserves original Graph item_id 'file-readme'!)
        self.assertEqual(fuse_fs._on_rename(b"/lu9876.tmp", b"/Readme.txt", 0), 0)
        self.assertIsNone(self.engine.get_node("/lu9876.tmp"))
        readme_after = self.engine.get_node("/Readme.txt")
        self.assertIsNotNone(readme_after)
        self.assertEqual(readme_after.item_id, "file-readme")
        self.assertEqual(self.mock_session.uploaded_files.get("file-readme"), autosave_v1)
        self.assertEqual(Path(readme_after.local_blob_path).read_bytes(), autosave_v1)

        # Unlink lock file -> deleted locally with ZERO Graph DELETE calls
        self.assertEqual(fuse_fs._on_unlink(b"/.~lock.Readme.txt#"), 0)
        self.assertEqual(self.mock_session.deleted_items, [])

        # 3. Verify ensure_hydrated NEVER clobbers in-progress local edits when size changes!
        edited_local = Path(readme_after.local_blob_path)
        edited_local.write_bytes(b"Shorter!")
        rehydrated = self.engine.ensure_hydrated("/Readme.txt")
        self.assertEqual(rehydrated.read_bytes(), b"Shorter!")

        # 4. Verify deferred retry on transient Graph 423 lock error (no -EIO returned to editor!)
        self.mock_session.fail_next_put = True
        self.assertEqual(
            fuse_fs._on_flush(b"/Readme.txt", str(edited_local).encode("utf-8")),
            0,
        )
        dirty_node = self.engine.get_node("/Readme.txt")
        self.assertEqual(dirty_node.sync_status, "dirty")
        self.assertEqual(Path(dirty_node.local_blob_path).read_bytes(), b"Shorter!")

        # 5. Direct rename of hydrated file + RENAME_NOREPLACE + folder rename with descendants + rmdir ENOTEMPTY
        self.assertEqual(fuse_fs._on_rename(b"/Readme.txt", b"/Readme_Renamed.txt", 0), 0)
        self.assertIsNone(self.engine.get_node("/Readme.txt"))
        renamed_node = self.engine.get_node("/Readme_Renamed.txt")
        self.assertIsNotNone(renamed_node)
        self.assertEqual(renamed_node.item_id, "file-readme")
        self.assertTrue(any(iid == "file-readme" and p.get("name") == "Readme_Renamed.txt" for iid, p in self.mock_session.patched_items))
        self.assertEqual(Path(renamed_node.local_blob_path).read_bytes(), b"Shorter!")

        # Move file into /Projects folder
        self.assertEqual(fuse_fs._on_rename(b"/Readme_Renamed.txt", b"/Projects/Readme_Moved.txt", 0), 0)
        moved_node = self.engine.get_node("/Projects/Readme_Moved.txt")
        self.assertIsNotNone(moved_node)
        self.assertEqual(moved_node.parent_path, "/Projects")

        # RENAME_NOREPLACE onto existing file must fail with -EEXIST
        self.assertEqual(
            fuse_fs._on_rename(b"/Projects/Readme_Moved.txt", b"/Projects/Budget2026.csv", 1),
            -errno_mod.EEXIST,
        )

        # rmdir on non-empty /Projects must return -ENOTEMPTY (never wipe folder!)
        self.assertEqual(fuse_fs._on_rmdir(b"/Projects"), -errno_mod.ENOTEMPTY)

        # Rename folder /Projects -> /WorkProjects updates all descendant paths!
        self.assertEqual(fuse_fs._on_rename(b"/Projects", b"/WorkProjects", 0), 0)
        self.assertIsNone(self.engine.get_node("/Projects"))
        self.assertIsNotNone(self.engine.get_node("/WorkProjects"))
        self.assertIsNotNone(self.engine.get_node("/WorkProjects/Budget2026.csv"))
        self.assertIsNotNone(self.engine.get_node("/WorkProjects/Readme_Moved.txt"))

        # utimens updates mtime cleanly
        target_mtime = 1700000000.0
        self.assertEqual(fuse_fs._on_utimens(b"/WorkProjects/Readme_Moved.txt", target_mtime), 0)
        self.assertAlmostEqual(self.engine.get_node("/WorkProjects/Readme_Moved.txt").mtime, target_mtime, delta=1.0)

        # 6. If live FUSE3 is available on this host, test real kernel rename, O_TRUNC, chmod, utime, statvfs & fsync!
        fuse_fs.start_in_background()
        if os.path.ismount(self.mount_dir):
            try:
                st_vfs = os.statvfs(self.mount_dir)
                self.assertGreater(st_vfs.f_bavail, 0)
                f_path = self.mount_dir / "WorkProjects" / "Readme_Moved.txt"
                os.chmod(f_path, 0o644)
                os.utime(f_path, (1700000100.0, 1700000100.0))
                # O_TRUNC overwrite with shorter bytes
                with open(f_path, "wb") as fp:
                    fp.write(b"OK")
                    fp.flush()
                    os.fsync(fp.fileno())
                self.assertEqual(f_path.read_bytes(), b"OK")
                # Kernel rename via os.rename
                f_new = self.mount_dir / "WorkProjects" / "Readme_Final.txt"
                os.rename(f_path, f_new)
                self.assertTrue(f_new.exists())
                self.assertFalse(f_path.exists())
                self.assertEqual(f_new.read_bytes(), b"OK")
            finally:
                fuse_fs.unmount()


if __name__ == "__main__":
    unittest.main(verbosity=2)
