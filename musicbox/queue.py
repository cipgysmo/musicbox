"""Job queue: worker threads running yt-dlp, live job state, cancel/retry."""
from __future__ import annotations

import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional

import yt_dlp
from pydantic import BaseModel, Field

from . import ytdl
from .destinations import ensure_root
from .settings import Config, Destination
from .store import Store

LOG_LIMIT = 250


class JobOptions(BaseModel):
    format: str = "m4a"
    quality: str = "192"
    naming: str = "{artist}/{album}/{title}"
    normalize: bool = False
    smart_tags: bool = True
    embed_thumbnail: bool = True
    split_chapters: bool = False
    skip_existing: bool = True
    playlist_items: Optional[str] = None


class Job(BaseModel):
    id: str
    url: str
    destination: str
    options: JobOptions = Field(default_factory=JobOptions)
    status: str = "queued"  # queued|running|done|partial|error|cancelled
    title: str = ""
    is_playlist: bool = False
    source: str = "manual"  # manual|subscription|shortcut
    subscription: Optional[str] = None
    total_items: int = 0
    done_items: int = 0
    failed_items: int = 0
    current: Optional[dict] = None
    files: List[dict] = Field(default_factory=list)
    error: Optional[str] = None
    log: List[dict] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    cancel_requested: bool = False


class QueueManager:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.version = 0
        self._jobs: Dict[str, Job] = {}
        self._pending: "queue.Queue[str]" = queue.Queue()
        self._threads: List[threading.Thread] = []
        self._lock = threading.RLock()
        self._changed: Callable[[], None] = lambda: None
        for job in store.jobs.values():
            try:
                model = Job.model_validate(job)
                if model.status == "running":
                    model.status = "interrupted"
                    model.error = "Server restarted while the job was running."
                self._jobs[model.id] = model
            except Exception:
                continue

    # ---- plumbing ----
    def set_change_callback(self, cb: Callable[[], None]) -> None:
        self._changed = cb

    def start(self) -> None:
        self.stop()
        for i in range(max(1, self.cfg.concurrency)):
            t = threading.Thread(target=self._worker, name=f"musicbox-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._threads.clear()

    def configure(self, cfg: Config) -> None:
        self.cfg = cfg
        if len(self._threads) != max(1, cfg.concurrency):
            self.start()

    def _touch(self) -> None:
        self.version += 1
        try:
            self._changed()
        except Exception:
            pass

    def _persist(self, job: Job) -> None:
        self.store.put_job(job.model_dump(mode="json"))

    # ---- public API ----
    def enqueue(
        self,
        url: str,
        destination: str,
        options: JobOptions,
        *,
        title: str = "",
        is_playlist: bool = False,
        total_items: int = 0,
        source: str = "manual",
        subscription: Optional[str] = None,
    ) -> Job:
        job = Job(
            id=uuid.uuid4().hex[:12],
            url=url.strip(),
            destination=destination or self.cfg.defaults.destination,
            options=options,
            title=title or url.strip(),
            is_playlist=is_playlist,
            total_items=total_items,
            source=source,
            subscription=subscription,
        )
        with self._lock:
            self._jobs[job.id] = job
        self._persist(job)
        self._pending.put(job.id)
        self._touch()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        job.cancel_requested = True
        if job.status == "queued":
            job.status = "cancelled"
            job.finished_at = time.time()
            self._log(job, "warn", "Cancelled before it started.")
            self._persist(job)
            self._touch()
        return True

    def forget(self, job_id: str) -> bool:
        with self._lock:
            if self._jobs.pop(job_id, None) is None:
                return False
        self.store.delete_job(job_id)
        self._touch()
        return True

    def retry(self, job_id: str) -> Optional[Job]:
        old = self._jobs.get(job_id)
        if not old:
            return None
        return self.enqueue(
            old.url,
            old.destination,
            old.options,
            title=old.title,
            is_playlist=old.is_playlist,
            source=old.source,
            subscription=old.subscription,
        )

    def snapshot(self, limit: int = 60) -> dict:
        jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)[:limit]
        running = [j for j in self._jobs.values() if j.status == "running"]
        queued = [j for j in self._jobs.values() if j.status == "queued"]
        return {
            "version": self.version,
            "concurrency": self.cfg.concurrency,
            "running": len(running),
            "queued": len(queued),
            "jobs": [j.model_dump(mode="json") for j in jobs],
        }

    def active_jobs(self) -> List[Job]:
        return [j for j in self._jobs.values() if j.status in ("queued", "running")]

    # ---- internals ----
    def _log(self, job: Job, level: str, message: str) -> None:
        if not message:
            return
        job.log.append({"at": time.time(), "level": level, "message": message[:400]})
        if len(job.log) > LOG_LIMIT:
            del job.log[: len(job.log) - LOG_LIMIT]

    def _worker(self) -> None:
        while True:
            job_id = self._pending.get()
            job = self._jobs.get(job_id)
            if not job:
                self._pending.task_done()
                continue
            try:
                self._run(job)
            except Exception as exc:  # noqa: BLE001 - never kill the worker
                job.status = "error"
                job.error = f"{type(exc).__name__}: {exc}"
                self._log(job, "error", job.error)
            finally:
                job.finished_at = job.finished_at or time.time()
                self._persist(job)
                self._touch()
                self._pending.task_done()

    def _run(self, job: Job) -> None:
        if job.cancel_requested:
            job.status = "cancelled"
            return
        dest: Destination = self.cfg.get_destination(job.destination)
        ensure_root(dest)

        job.status = "running"
        job.started_at = time.time()
        self._persist(job)
        self._touch()

        last_error = {"message": ""}

        def on_log(level: str, message: str) -> None:
            self._log(job, level, message)
            if level == "error" and message.upper().lstrip().startswith("ERROR"):
                job.failed_items += 1
                last_error["message"] = message
            self._touch()

        def on_progress(data: dict) -> None:
            job.current = data
            if data.get("count"):
                job.total_items = max(job.total_items, int(data["count"]))
            self._touch()

        def on_record(info: dict) -> None:
            filepath = info.get("filepath") or ""
            path = Path(filepath)
            try:
                rel = _relative(dest, filepath)
            except ValueError:
                rel = path.name
            entry = {
                "path": rel,
                "absolute": filepath,
                "destination": dest.id,
                "job_id": job.id,
                "format": job.options.format,
                "video_id": info.get("id"),
                "title": info.get("title") or info.get("fulltitle"),
                "artist": info.get("artist"),
                "album": info.get("album"),
                "duration": info.get("duration"),
                "size": path.stat().st_size if path.exists() else None,
                "added_at": time.time(),
            }
            job.files.append(entry)
            if len(job.files) > 500:
                del job.files[: len(job.files) - 500]
            job.done_items += 1
            if entry["video_id"]:
                self.store.record(entry["video_id"], dest.id, entry)
            self._touch()

        # yt-dlp's ignoreerrors mode can swallow DownloadCancelled, so track it ourselves.
        cancel_seen = threading.Event()

        def cancelled() -> bool:
            if job.cancel_requested:
                cancel_seen.set()
            return job.cancel_requested

        opts = ytdl.build_opts(
            self.cfg,
            dest,
            fmt=job.options.format,
            quality=job.options.quality,
            naming=job.options.naming,
            normalize=job.options.normalize,
            smart_tags=job.options.smart_tags,
            embed_thumbnail=job.options.embed_thumbnail,
            split_chapters=job.options.split_chapters,
            skip_existing=job.options.skip_existing,
            playlist_items=job.options.playlist_items,
            log=on_log,
            progress=ytdl.make_progress_hook(on_progress, cancelled),
        )

        attempts = max(1, self.cfg.retries_per_job)
        retcode = 0
        for attempt in range(1, attempts + 1):
            if job.cancel_requested:
                job.status = "cancelled"
                return
            ydl = yt_dlp.YoutubeDL(opts)
            ydl.add_post_processor(ytdl.MetadataPP(ydl), when="before_dl")
            # 'after_move' = once the file is in its final home, so info['filepath'] is final.
            ydl.add_post_processor(ytdl.RecordPP(ydl, on_record), when="after_move")
            try:
                ydl.download([job.url])
                retcode = ydl._download_retcode
                break
            except yt_dlp.utils.DownloadCancelled:
                cancel_seen.set()
            except yt_dlp.utils.DownloadError as exc:
                if cancel_seen.is_set():
                    break
                message = ytdl._clean(str(exc))
                # YouTube intermittently answers 403/5xx; retry the whole job if nothing landed yet.
                if attempt < attempts and not job.done_items and _is_transient(message):
                    self._log(job, "warn", f"Transient failure, retry {attempt}/{attempts - 1}: {message}")
                    job.failed_items = 0
                    time.sleep(5 * attempt)
                    continue
                job.error = message
                job.status = "partial" if job.done_items else "error"
                self._log(job, "error", job.error)
                return

        if cancel_seen.is_set():
            job.cancel_requested = False
            job.status = "cancelled"
            self._log(job, "warn", "Cancelled.")
            return
        if retcode and not job.done_items:
            job.status = "error"
            job.error = last_error["message"] or f"yt-dlp exited with code {retcode}"
        elif job.failed_items or retcode:
            job.status = "partial"
            job.error = job.error or last_error["message"] or f"{job.failed_items} item(s) failed"
        else:
            job.status = "done"


TRANSIENT_MARKERS = (
    "403: forbidden",
    "http error 5",
    "unable to download video data",
    "unable to download",
    "timed out",
    "connection reset",
    "temporary failure in name resolution",
    "getaddrinfo failed",
    "http error unknown",
)


def _is_transient(message: str) -> bool:
    lowered = (message or "").lower()
    return any(marker in lowered for marker in TRANSIENT_MARKERS)


def _relative(dest: Destination, filename: str) -> str:
    root = dest.root
    p = Path(filename).resolve()
    if root == p:
        return p.name
    return p.relative_to(root).as_posix()
