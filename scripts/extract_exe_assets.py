#!/usr/bin/env python3
"""
Extracts official OneDrive icons, Files On-Demand status overlays, and metadata
from the Windows OneDriveSetup.exe package for use in the Linux Flatpak & Dolphin plugin.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
EXE_PATH = ROOT_DIR / "OneDriveSetup.exe"
EXTRACTED_DIR = ROOT_DIR / "assets" / "extracted"
ICONS_DIR = ROOT_DIR / "assets" / "icons"


def extract_from_exe(exe_path: Path = EXE_PATH) -> dict:
    EXTRACTED_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_DIR.mkdir(parents=True, exist_ok=True)

    if exe_path.exists():
        cmd = [
            "7z",
            "x",
            "-y",
            str(exe_path),
            f"-o{EXTRACTED_DIR}",
            "com.microsoft.onedrive.nucleus.auth.provider.json",
            "OneDrive.VisualElementsManifest.xml",
            "OneDriveLogo.png",
            "OneDrive.Sync.Service.png",
            "AppBlue.png",
            "AppWhite.png",
            "AppErrorBlue.png",
            "AppErrorWhite.png",
            "Assets/*",
            "LogoImages/*",
            "images/darkTheme/*.svg",
            "images/lightTheme/*.svg",
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Map extracted official SVGs and PNGs to canonical Linux/Dolphin icon names
    light_svg = EXTRACTED_DIR / "images" / "lightTheme"
    dark_svg = EXTRACTED_DIR / "images" / "darkTheme"

    icon_mapping = {
        # Dolphin File/Folder Status Overlays (from official OneDrive Files On-Demand SVGs)
        "onedrive-status-online-only.svg": light_svg / "FRE_Tutorial_FilesOnDemand_OnlineOnly.svg",
        "onedrive-status-hydrated.svg": light_svg / "FRE_Tutorial_FilesOnDemand_Placeholder.svg",
        "onedrive-status-pinned.svg": light_svg / "FRE_Tutorial_FilesOnDemand_Important.svg",
        "onedrive-status-synced.svg": light_svg / "CloudIconSynced.svg",
        "onedrive-status-syncing.svg": light_svg / "CloudIconSyncing.svg",
        "onedrive-status-paused.svg": light_svg / "CloudIconPaused.svg",
        "onedrive-status-error.svg": light_svg / "CloudIconError.svg",
        "onedrive-status-warning.svg": light_svg / "CloudIconWarning.svg",
        "onedrive-status-offline.svg": light_svg / "CloudIconOffline.svg",
        "onedrive-sharepoint-shortcut.svg": dark_svg / "addedFolderIcon_win.svg",
        "onedrive-cloud-blue.svg": dark_svg / "blue_cloud.svg",
        # App icons
        "org.onedrive.LinuxClient.svg": dark_svg / "blue_cloud.svg",
        "org.onedrive.LinuxClient-256.png": EXTRACTED_DIR / "Assets" / "Square44x44Logo.targetsize-256.png",
        "org.onedrive.LinuxClient-48.png": EXTRACTED_DIR / "Assets" / "Square44x44Logo.targetsize-48.png",
        "org.onedrive.LinuxClient-32.png": EXTRACTED_DIR / "Assets" / "Square44x44Logo.targetsize-32.png",
        "org.onedrive.LinuxClient-24.png": EXTRACTED_DIR / "Assets" / "Square44x44Logo.targetsize-24.png",
        "org.onedrive.LinuxClient-16.png": EXTRACTED_DIR / "Assets" / "Square44x44Logo.targetsize-16.png",
    }

    installed = {}
    import re
    for target_name, src_path in icon_mapping.items():
        if src_path.exists():
            dst = ICONS_DIR / target_name
            if src_path.suffix.lower() == ".svg":
                svg_text = src_path.read_text(encoding="utf-8", errors="ignore")
                # Remove existing width/height on root <svg> and inject width="64" height="64"
                def fix_svg_tag(match: re.Match) -> str:
                    tag = match.group(0)
                    tag = re.sub(r'\s+width="[^"]*"', "", tag)
                    tag = re.sub(r'\s+height="[^"]*"', "", tag)
                    return tag[:-1] + ' width="64" height="64">'
                svg_text = re.sub(r"<svg\b[^>]*>", fix_svg_tag, svg_text, count=1)
                dst.write_text(svg_text, encoding="utf-8")
            else:
                shutil.copy2(src_path, dst)
            installed[target_name] = f"assets/icons/{target_name}"

    metadata = {
        "source_package": exe_path.name,
        "source_version": "26.189.0928.0009",
        "icons": installed,
    }
    auth_json = EXTRACTED_DIR / "com.microsoft.onedrive.nucleus.auth.provider.json"
    if auth_json.exists():
        metadata["nucleus_auth_provider"] = json.loads(auth_json.read_text(encoding="utf-8", errors="ignore"))

    manifest_out = ICONS_DIR / "asset_manifest.json"
    manifest_out.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return metadata


if __name__ == "__main__":
    meta = extract_from_exe()
    print(f"Extracted {len(meta['icons'])} official OneDrive icons from {meta['source_package']} ({meta['source_version']}).")
