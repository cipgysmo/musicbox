"""Library browsing over the filesystem, plus retention/cleanup."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Iterable, List, Optional

from .destinations import safe_join
from .settings import Config, Destination
from .store import Store

AUDIO_EXT = {
    ".m4a", ".mp3", ".opus", ".flac", ".wav", ".ogg", ".oga", ".aac", ".m4b", ".webm", ".alac",
}
SKIP_DIRS = {".musicbox-tmp", ".fseventsd", "@eaDir", ".DS_Store", ".Trash", "$RECYCLE.BIN", "System Volume Information"}
MAX_WALK_FILES = 20000


def _is_hidden(name: str) -> bool:
    return name.startswith(".") or name in SKIP_DIRS


def iter_audio(root: Path, limit: int = MAX_WALK_FILES) -> Iterable[Path]:
    if not root.is_dir():
        return
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = [d for d in dirnames if not _is_hidden(d)]
        for name in filenames:
            if _is_hidden(name):
                continue
            if Path(name).suffix.lower() not in AUDIO_EXT:
                continue
            yield Path(dirpath) / name
            count += 1
            if count >= limit:
                return


def listing(
    dest: Destination, query: str = "", subdir: str = "", limit: int = 2000
) -> dict:
    root = dest.root
    base = safe_join(root, subdir) if subdir else root
    q = (query or "").strip().lower()
    files: List[dict] = []
    total_bytes = 0
    scanned = 0
    if not base.is_dir():
        return {"destination": dest.id, "path": subdir, "files": [], "total_bytes": 0, "count": 0}
    for path in iter_audio(base):
        scanned += 1
        try:
            st = path.stat()
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        if q and q not in rel.lower():
            continue
        total_bytes += st.st_size
        if len(files) < limit:
            files.append(
                {
                    "path": rel,
                    "name": path.name,
                    "dir": str(path.parent.relative_to(root)),
                    "size": st.st_size,
                    "modified": st.st_mtime,
                }
            )
    files.sort(key=lambda f: f["modified"], reverse=True)
    return {
        "destination": dest.id,
        "name": dest.name,
        "path": subdir or "/",
        "files": files,
        "count": len(files),
        "scanned": scanned,
        "total_bytes": total_bytes,
    }


def tree(dest: Destination, subdir: str = "", depth: int = 2) -> List[dict]:
    root = dest.root
    base = safe_join(root, subdir) if subdir else root
    out: List[dict] = []
    if not base.is_dir():
        return out
    for entry in sorted(base.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        if _is_hidden(entry.name):
            continue
        rel = entry.relative_to(root).as_posix()
        if entry.is_dir():
            kids = tree(dest, rel, depth - 1) if depth > 1 else []
            out.append({"type": "dir", "name": entry.name, "path": rel, "children": kids})
        elif entry.suffix.lower() in AUDIO_EXT:
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
            out.append({"type": "file", "name": entry.name, "path": rel, "size": size})
    return out


def stats(cfg: Config, store: Store) -> dict:
    per_dest = []
    for dest in cfg.destinations:
        root = dest.root
        item = {"id": dest.id, "name": dest.name, "path": root.as_posix(), "files": 0, "bytes": 0}
        if root.is_dir():
            for path in iter_audio(root, limit=MAX_WALK_FILES):
                try:
                    item["bytes"] += path.stat().st_size
                    item["files"] += 1
                except OSError:
                    continue
        per_dest.append(item)
    return {
        "destinations": per_dest,
        "history_entries": len(store.history),
        "subscriptions": len(store.subscriptions),
    }


def delete_file(dest: Destination, rel: str) -> dict:
    path = safe_join(dest.root, rel)
    if not path.is_file():
        raise FileNotFoundError(rel)
    size = path.stat().st_size
    path.unlink()
    return {"deleted": rel, "size": size}


def apply_retention(cfg: Config, store: Store) -> dict:
    """Drop server-side copies that are older than the destination's retention window."""
    removed = []
    skipped = 0
    now = time.time()
    for dest in cfg.destinations:
        if dest.retention_days <= 0:
            continue
        cutoff = now - dest.retention_days * 86400
        for key, entry in list(store.history.items()):
            if entry.get("destination") != dest.id:
                continue
            if float(entry.get("seen_at", 0)) > cutoff:
                continue
            try:
                path = safe_join(dest.root, entry.get("path", ""))
                if path.is_file():
                    path.unlink()
                    removed.append(entry.get("path"))
                store.history.pop(key, None)
            except Exception:
                skipped += 1
    if removed:
        store._flush("history.json", store.history)
    return {"removed": len(removed), "skipped": skipped, "paths": removed[:50]}


def clean_tmp(cfg: Config, max_age_hours: float = 12.0) -> int:
    """Remove leftover partial downloads from crashed/killed jobs."""
    removed = 0
    cutoff = time.time() - max_age_hours * 3600
    for dest in cfg.destinations:
        tmp = dest.root / ".musicbox-tmp"
        if not tmp.is_dir():
            continue
        for path in tmp.glob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
    return removed
