"""Destination handling: local paths, bind-mounted datasets, optional managed SMB mounts."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from .settings import Destination, expand

MOUNT_STATES: dict[str, dict] = {}


def is_mountpoint(path: Path) -> bool:
    """True if path (or an ancestor) is its own mount, i.e. a bind-mounted dataset/share."""
    try:
        cur = path
        while True:
            if cur.stat().st_dev != cur.parent.stat().st_dev:
                return True
            if cur.parent == cur:
                return False
            cur = cur.parent
    except OSError:
        return False


def ensure_root(dest: Destination) -> Path:
    root = dest.root
    root.mkdir(parents=True, exist_ok=True)
    return root


def check(dest: Destination) -> dict:
    """Report whether a destination is usable, and how much room it has."""
    root = dest.root
    out = {
        "id": dest.id,
        "name": dest.name,
        "path": root.as_posix(),
        "exists": root.exists(),
        "is_dir": root.is_dir(),
        "writable": False,
        "mounted": is_mountpoint(root),
        "managed_mount": bool(dest.smb and dest.smb.url),
        "total": None,
        "free": None,
        "error": None,
        "mount": MOUNT_STATES.get(dest.id),
    }
    if not root.exists():
        out["error"] = (
            "Path does not exist. On TrueNAS, add it as a storage mount for the app "
            "(Datasets > your music dataset)."
        )
        return out
    probe = root / ".musicbox-write-test"
    try:
        probe.write_text("ok")
        probe.unlink()
        out["writable"] = True
    except OSError as exc:
        out["error"] = f"Not writable: {exc}"
    try:
        usage = shutil.disk_usage(root)
        out["total"] = usage.total
        out["free"] = usage.free
    except OSError:
        pass
    return out


def _smb_target(url: str) -> tuple[str, str]:
    """//host/share/sub or smb://host/share/sub -> (host/share, sub)"""
    raw = url.strip()
    for prefix in ("smb://", "cifs://", "//"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    parts = [p for p in raw.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Bad SMB URL: {url}")
    return "/".join(parts[:2]), "/".join(parts[2:])


def mount(dest: Destination, force: bool = False) -> dict:
    """Mount a managed SMB share (macOS: mount_smbfs, Linux: mount.cifs)."""
    if not dest.smb or not dest.smb.url:
        raise ValueError("Destination has no SMB URL")
    root = Path(dest.path)
    if root.exists() and is_mountpoint(root) and not force:
        return {"mounted": True, "detail": "already mounted", "path": root.as_posix()}
    root.mkdir(parents=True, exist_ok=True)
    share, sub = _smb_target(dest.smb.url)
    if sub:
        share_target = f"{share}/{sub}"
    else:
        share_target = share
    if os.uname().sysname == "Darwin":
        creds = ""
        if dest.smb.user:
            creds = f"{dest.smb.user}"
            if dest.smb.password:
                creds += f":{dest.smb.password}"
        source = f"//{creds}@{share_target}"
        cmd = ["mount_smbfs", source, str(root)]
    else:
        opts = ",".join(
            filter(
                None,
                [
                    "vers=3.0",
                    f"username={dest.smb.user}" if dest.smb.user else "guest",
                    f"password={dest.smb.password}" if dest.smb.password else "",
                    "uid=0",
                    "file_mode=0664",
                    "dir_mode=0775",
                ],
            )
        )
        cmd = ["mount", "-t", "cifs", f"//{share_target}", str(root), "-o", opts]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Mount helper not available: {exc}") from exc
    except subprocess.TimeoutExpired:
        raise RuntimeError("Mount timed out")
    ok = proc.returncode == 0
    state = {
        "mounted": ok,
        "detail": (proc.stderr or proc.stdout or "").strip()[:400],
        "at": time.time(),
        "path": root.as_posix(),
    }
    MOUNT_STATES[dest.id] = state
    if not ok:
        raise RuntimeError(state["detail"] or "Mount failed")
    return state


def unmount(dest: Destination) -> dict:
    root = Path(dest.path)
    if os.uname().sysname == "Darwin":
        cmd = ["umount", str(root)]
    else:
        cmd = ["umount", str(root)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    state = {
        "mounted": proc.returncode == 0,
        "detail": (proc.stderr or proc.stdout or "").strip()[:400],
        "at": time.time(),
    }
    MOUNT_STATES[dest.id] = state
    return state


def safe_join(root: Path, rel: str) -> Path:
    """Join and refuse anything that escapes the destination root."""
    root = expand(root.as_posix())
    candidate = (root / str(rel or "")).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("Path escapes the destination")
    return candidate


def human_bytes(n: int | None) -> str:
    if not n:
        return "-"
    val = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024:
            return f"{val:.1f} {unit}"
        val /= 1024
    return f"{val:.1f} PiB"
