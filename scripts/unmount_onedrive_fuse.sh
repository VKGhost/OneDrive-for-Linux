#!/usr/bin/env bash
# Gracefully unmounts all OneDrive for Linux FUSE mounts (including custom sync directories)
# on application exit, user sign-out, or laptop reboot/shutdown.
set -uo pipefail

python3 - << 'PY'
import json
import os
import re
import subprocess
from pathlib import Path

def decode_proc_path(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)

targets = []

# 1. Discover all active or stale fuse.onedrive-linux-fuse mounts in /proc/mounts
proc_mounts = Path("/proc/mounts")
if proc_mounts.exists():
    for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 3 and ("onedrive-linux-fuse" in parts[0] or "onedrive-linux-fuse" in parts[2]):
            decoded = decode_proc_path(parts[1])
            if decoded not in targets:
                targets.append(decoded)

# 2. Also include configured mount_path and custom_sync_dirs from config.json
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
