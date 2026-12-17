"""Small JSON-on-disk store for jobs, subscriptions and download history."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

MAX_JOBS = 300


class Store:
    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.jobs: Dict[str, dict] = {}
        self.subscriptions: Dict[str, dict] = {}
        self.history: Dict[str, dict] = {}
        self._load("jobs.json", self.jobs)
        self._load("subscriptions.json", self.subscriptions)
        self._load("history.json", self.history)

    def _path(self, name: str) -> Path:
        return self.dir / name

    def _load(self, name: str, into: dict) -> None:
        p = self._path(name)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text() or "{}")
            if isinstance(data, dict):
                into.update(data)
        except Exception:
            backup = p.with_suffix(".corrupt")
            try:
                p.rename(backup)
            except OSError:
                pass

    def _flush(self, name: str, data: dict) -> None:
        p = self._path(name)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=0, default=str))
        os.replace(tmp, p)

    # ---- jobs ----
    def put_job(self, job: dict) -> None:
        with self._lock:
            self.jobs[job["id"]] = job
            if len(self.jobs) > MAX_JOBS:
                for key in sorted(self.jobs, key=lambda j: self.jobs[j].get("created_at", 0))[
                    : len(self.jobs) - MAX_JOBS
                ]:
                    self.jobs.pop(key, None)
            self._flush("jobs.json", self.jobs)

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            if self.jobs.pop(job_id, None) is not None:
                self._flush("jobs.json", self.jobs)

    # ---- subscriptions ----
    def put_subscription(self, sub: dict) -> None:
        with self._lock:
            self.subscriptions[sub["id"]] = sub
            self._flush("subscriptions.json", self.subscriptions)

    def delete_subscription(self, sub_id: str) -> None:
        with self._lock:
            if self.subscriptions.pop(sub_id, None) is not None:
                self._flush("subscriptions.json", self.subscriptions)

    # ---- history (one entry per yt-id + destination) ----
    def record(self, video_id: str, destination: str, entry: dict) -> None:
        key = f"{destination}:{video_id}"
        with self._lock:
            self.history[key] = {**entry, "seen_at": time.time()}
            self._flush("history.json", self.history)

    def has(self, video_id: str, destination: str) -> bool:
        with self._lock:
            return f"{destination}:{video_id}" in self.history

    def history_for(self, destination: str | None = None) -> List[dict]:
        with self._lock:
            items = list(self.history.values())
        if destination:
            items = [i for i in items if i.get("destination") == destination]
        return sorted(items, key=lambda i: i.get("seen_at", 0), reverse=True)
