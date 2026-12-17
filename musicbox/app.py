"""FastAPI app: REST API, SSE queue feed, WebDAV, iOS-Shortcuts endpoint."""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

import yt_dlp
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import library as lib
from . import ytdl
from .destinations import check as dest_check
from .destinations import ensure_root
from .destinations import mount as dest_mount
from .destinations import unmount as dest_unmount
from .queue import Job, JobOptions, QueueManager
from .settings import (
    FORMATS,
    VERSION,
    Config,
    Destination,
    load_config,
    save_config,
)
from .store import Store
from .webdav import file_response, install_webdav

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AppState:
    def __init__(self) -> None:
        self.cfg: Config = load_config()
        self.store = Store(self.cfg.dir())
        self.queue = QueueManager(self.cfg, self.store)
        self.update: dict = {"running": False, "detail": "", "at": 0.0}

    def save(self) -> None:
        save_config(self.cfg)
        self.queue.configure(self.cfg)


STATE = AppState()
STATE.queue.start()


# ---------------------------------------------------------------- auth
def _const_eq(a: str, b: str) -> bool:
    return secrets.compare_digest(str(a), str(b))


def require_token(request: Request) -> None:
    token = STATE.cfg.server.token
    if not token:
        return
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer ") and _const_eq(header[7:].strip(), token):
        return
    if _const_eq(request.headers.get("x-access-token", ""), token):
        return
    if _const_eq(request.query_params.get("token", ""), token):
        return
    if header.lower().startswith("basic "):
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8", "replace")
            _, _, pwd = raw.partition(":")
            if _const_eq(pwd, token):
                return
        except Exception:
            pass
    raise HTTPException(
        status_code=401,
        detail="Missing or wrong token. Set MUSICBOX_TOKEN, or send it as ?token=... / Bearer.",
        headers={"WWW-Authenticate": 'Basic realm="musicbox", Bearer'},
    )


# ---------------------------------------------------------------- models
class ProbeRequest(BaseModel):
    target: str
    search_limit: int = 10


class DownloadRequest(BaseModel):
    targets: List[str] = Field(default_factory=list)
    destination: Optional[str] = None
    format: Optional[str] = None
    quality: Optional[str] = None
    naming: Optional[str] = None
    normalize: Optional[bool] = None
    smart_tags: Optional[bool] = None
    embed_thumbnail: Optional[bool] = None
    split_chapters: Optional[bool] = None
    skip_existing: Optional[bool] = None
    playlist_items: Optional[str] = None
    playlist: Optional[bool] = None
    source: str = "manual"

    def options(self, cfg: Config) -> JobOptions:
        d = cfg.defaults
        return JobOptions(
            format=self.format or d.format,
            quality=self.quality or d.quality,
            naming=self.naming or d.naming,
            normalize=d.normalize if self.normalize is None else self.normalize,
            smart_tags=d.smart_tags if self.smart_tags is None else self.smart_tags,
            embed_thumbnail=d.embed_thumbnail if self.embed_thumbnail is None else self.embed_thumbnail,
            split_chapters=d.split_chapters if self.split_chapters is None else self.split_chapters,
            skip_existing=d.skip_existing if self.skip_existing is None else self.skip_existing,
            playlist_items=self.playlist_items,
        )


class SubscriptionIn(BaseModel):
    url: str
    title: str = ""
    destination: Optional[str] = None
    interval_minutes: int = 180
    enabled: bool = True
    format: Optional[str] = None
    quality: Optional[str] = None
    naming: Optional[str] = None
    normalize: Optional[bool] = None
    smart_tags: Optional[bool] = None
    split_chapters: Optional[bool] = None


class SubscriptionPatch(BaseModel):
    url: Optional[str] = None
    title: Optional[str] = None
    destination: Optional[str] = None
    interval_minutes: Optional[int] = None
    enabled: Optional[bool] = None
    format: Optional[str] = None
    quality: Optional[str] = None
    naming: Optional[str] = None


# ---------------------------------------------------------------- app
from contextlib import asynccontextmanager  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Create destination folders up front so the UI reports them as usable on first run.
    for dest in STATE.cfg.destinations:
        try:
            ensure_root(dest)
        except OSError as exc:
            print(f"[musicbox] could not create destination {dest.id}: {exc}")
    task = asyncio.create_task(scheduler())
    yield
    task.cancel()


app = FastAPI(
    title="musicbox",
    version=VERSION,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)
install_webdav(app, STATE.cfg, auth_dep=require_token)


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "version": VERSION,
        "ytdlp": yt_dlp.version.__version__,
        "ffmpeg": ytdl.FFMPEG or "MISSING",
        "running": STATE.queue.snapshot()["running"],
        "queued": STATE.queue.snapshot()["queued"],
    }


@app.get("/api/info", dependencies=[Depends(require_token)])
async def info() -> dict:
    cfg = STATE.cfg
    return {
        "version": VERSION,
        "ytdlp": yt_dlp.version.__version__,
        "ffmpeg": ytdl.FFMPEG or "MISSING",
        "python": sys.version.split()[0],
        "formats": list(FORMATS),
        "auth_required": bool(cfg.server.token),
        "data_dir": cfg.dir().as_posix(),
        "concurrency": cfg.concurrency,
        "defaults": cfg.defaults.model_dump(),
        "destinations": [
            {**d.model_dump(), "resolved": d.root.as_posix()} for d in cfg.destinations
        ],
        "update": STATE.update,
    }


@app.post("/api/probe", dependencies=[Depends(require_token)])
async def probe(body: ProbeRequest) -> dict:
    try:
        return await asyncio.to_thread(ytdl.probe, STATE.cfg, body.target, body.search_limit)
    except ytdl.ProbeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/download", dependencies=[Depends(require_token)])
async def download(body: DownloadRequest) -> dict:
    targets = [t.strip() for t in body.targets if t and t.strip()]
    if not targets:
        raise HTTPException(status_code=400, detail="No URLs given.")
    opts = body.options(STATE.cfg)
    jobs = []
    for target in targets:
        is_playlist = body.playlist
        title = target
        count = 0
        if is_playlist is None:
            try:
                found = await asyncio.to_thread(ytdl.probe, STATE.cfg, target)
                is_playlist = found["is_playlist"]
                title = found["title"]
                count = found["count"]
            except ytdl.ProbeError:
                is_playlist = True
        job = STATE.queue.enqueue(
            target,
            body.destination or STATE.cfg.defaults.destination,
            opts,
            title=title,
            is_playlist=is_playlist,
            total_items=count,
            source=body.source,
        )
        jobs.append(job.id)
    return {"jobs": jobs}


@app.get("/api/fetch", dependencies=[Depends(require_token)])
async def fetch(
    url: str = Query(..., description="YouTube video or playlist URL"),
    destination: Optional[str] = None,
    format: Optional[str] = None,
    quality: Optional[str] = None,
) -> dict:
    """GET-friendly endpoint for iOS Shortcuts / bookmarklets."""
    opts = DownloadRequest(targets=[url], destination=destination, format=format, quality=quality).options(
        STATE.cfg
    )
    job = STATE.queue.enqueue(
        url, destination or STATE.cfg.defaults.destination, opts, source="shortcut"
    )
    return {"job": job.id, "status": job.status, "title": job.title}


@app.get("/api/jobs", dependencies=[Depends(require_token)])
async def jobs(limit: int = 60) -> dict:
    return STATE.queue.snapshot(limit)


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
async def job_detail(job_id: str) -> dict:
    job = STATE.queue.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Unknown job")
    return job.model_dump(mode="json")


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_token)])
async def job_cancel(job_id: str) -> dict:
    if not STATE.queue.cancel(job_id):
        raise HTTPException(status_code=404, detail="Unknown job")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry", dependencies=[Depends(require_token)])
async def job_retry(job_id: str) -> dict:
    job = STATE.queue.retry(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Unknown job")
    return {"job": job.id}


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
async def job_forget(job_id: str) -> dict:
    if not STATE.queue.forget(job_id):
        raise HTTPException(status_code=404, detail="Unknown job")
    return {"ok": True}


@app.get("/api/events")
async def events(request: Request) -> StreamingResponse:
    token = STATE.cfg.server.token
    if token and not (
        _const_eq(request.query_params.get("token", ""), token)
        or _const_eq(request.headers.get("x-access-token", ""), token)
    ):
        raise HTTPException(status_code=401, detail="Missing token")

    async def stream():
        last = -1
        idle = 0
        while True:
            if await request.is_disconnected():
                break
            snap = STATE.queue.snapshot()
            if snap["version"] != last:
                last = snap["version"]
                idle = 0
                yield f"event: queue\ndata: {json.dumps(snap, default=str)}\n\n"
            else:
                idle += 1
                if idle >= 30:
                    idle = 0
                    yield ": keep-alive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# ---------------------------------------------------------------- destinations
@app.get("/api/destinations", dependencies=[Depends(require_token)])
async def destinations() -> dict:
    out = []
    for d in STATE.cfg.destinations:
        try:
            info = await asyncio.to_thread(dest_check, d)
        except Exception as exc:  # noqa: BLE001
            info = {"id": d.id, "name": d.name, "path": d.root.as_posix(), "error": str(exc)}
        out.append({**d.model_dump(), "check": info})
    return {"destinations": out, "default": STATE.cfg.defaults.destination}


class DestinationIn(BaseModel):
    id: str
    name: str
    path: str
    enabled: bool = True
    retention_days: int = 0
    smb_url: str = ""
    smb_user: str = ""
    smb_password: str = ""
    smb_auto_mount: bool = True


@app.post("/api/destinations", dependencies=[Depends(require_token)])
async def add_destination(body: DestinationIn) -> dict:
    if any(d.id == body.id for d in STATE.cfg.destinations):
        raise HTTPException(status_code=409, detail="Destination id already exists")
    dest = Destination(
        id=body.id.strip(),
        name=body.name.strip() or body.id,
        path=body.path.strip(),
        enabled=body.enabled,
        retention_days=body.retention_days,
    )
    if body.smb_url:
        dest.smb = {
            "url": body.smb_url,
            "user": body.smb_user,
            "password": body.smb_password,
            "auto_mount": body.smb_auto_mount,
        }
    STATE.cfg.destinations.append(dest)
    try:
        ensure_root(dest)
    except OSError:
        pass
    STATE.save()
    return {"ok": True, "id": dest.id}


@app.put("/api/destinations/{dest_id}", dependencies=[Depends(require_token)])
async def edit_destination(dest_id: str, body: DestinationIn) -> dict:
    for i, d in enumerate(STATE.cfg.destinations):
        if d.id == dest_id:
            new = body.model_dump()
            merged = d.model_dump()
            merged.update(
                {
                    "name": new["name"],
                    "path": new["path"],
                    "enabled": new["enabled"],
                    "retention_days": new["retention_days"],
                }
            )
            if new["smb_url"]:
                merged["smb"] = {
                    "url": new["smb_url"],
                    "user": new["smb_user"],
                    "password": new["smb_password"],
                    "auto_mount": new["smb_auto_mount"],
                }
            else:
                merged["smb"] = None
            STATE.cfg.destinations[i] = Destination.model_validate(merged)
            STATE.save()
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Unknown destination")


@app.delete("/api/destinations/{dest_id}", dependencies=[Depends(require_token)])
async def remove_destination(dest_id: str) -> dict:
    before = len(STATE.cfg.destinations)
    STATE.cfg.destinations = [d for d in STATE.cfg.destinations if d.id != dest_id]
    if len(STATE.cfg.destinations) == before:
        raise HTTPException(status_code=404, detail="Unknown destination")
    if STATE.cfg.defaults.destination == dest_id and STATE.cfg.destinations:
        STATE.cfg.defaults.destination = STATE.cfg.destinations[0].id
    STATE.save()
    return {"ok": True}


@app.post("/api/destinations/{dest_id}/mount", dependencies=[Depends(require_token)])
async def mount_destination(dest_id: str) -> dict:
    dest = STATE.cfg.get_destination(dest_id)
    if dest.id != dest_id:
        raise HTTPException(status_code=404, detail="Unknown destination")
    try:
        return await asyncio.to_thread(dest_mount, dest)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/destinations/{dest_id}/unmount", dependencies=[Depends(require_token)])
async def unmount_destination(dest_id: str) -> dict:
    dest = STATE.cfg.get_destination(dest_id)
    if dest.id != dest_id:
        raise HTTPException(status_code=404, detail="Unknown destination")
    return await asyncio.to_thread(dest_unmount, dest)


# ---------------------------------------------------------------- library
@app.get("/api/library", dependencies=[Depends(require_token)])
async def library_list(
    destination: Optional[str] = None,
    q: str = "",
    subdir: str = "",
    limit: int = 1000,
) -> dict:
    dest = STATE.cfg.get_destination(destination)
    return await asyncio.to_thread(lib.listing, dest, q, subdir, limit)


@app.get("/api/library/tree", dependencies=[Depends(require_token)])
async def library_tree(destination: Optional[str] = None, subdir: str = "", depth: int = 2) -> dict:
    dest = STATE.cfg.get_destination(destination)
    return {"destination": dest.id, "tree": await asyncio.to_thread(lib.tree, dest, subdir, depth)}


@app.get("/api/file", dependencies=[Depends(require_token)])
async def get_file(
    request: Request, destination: Optional[str] = None, path: str = Query(...), dl: int = 0
) -> Response:
    dest = STATE.cfg.get_destination(destination)
    try:
        target = lib.safe_join(dest.root, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="No such file")
    return file_response(target, request, download=bool(dl))


@app.delete("/api/file", dependencies=[Depends(require_token)])
async def delete_file(destination: Optional[str] = None, path: str = Query(...)) -> dict:
    dest = STATE.cfg.get_destination(destination)
    try:
        return await asyncio.to_thread(lib.delete_file, dest, path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="No such file")


@app.get("/api/history", dependencies=[Depends(require_token)])
async def history(destination: Optional[str] = None, limit: int = 200) -> dict:
    items = STATE.store.history_for(destination)[:limit]
    return {"items": items}


@app.get("/api/stats", dependencies=[Depends(require_token)])
async def stats() -> dict:
    data = await asyncio.to_thread(lib.stats, STATE.cfg, STATE.store)
    data["queue"] = {k: v for k, v in STATE.queue.snapshot().items() if k != "jobs"}
    return data


# ---------------------------------------------------------------- settings
class SettingsPatch(BaseModel):
    format: Optional[str] = None
    quality: Optional[str] = None
    naming: Optional[str] = None
    normalize: Optional[bool] = None
    smart_tags: Optional[bool] = None
    embed_thumbnail: Optional[bool] = None
    split_chapters: Optional[bool] = None
    skip_existing: Optional[bool] = None
    destination: Optional[str] = None
    concurrency: Optional[int] = None
    max_playlist_items: Optional[int] = None
    token: Optional[str] = None
    port: Optional[int] = None


@app.put("/api/settings", dependencies=[Depends(require_token)])
async def patch_settings(body: SettingsPatch) -> dict:
    cfg = STATE.cfg
    data = body.model_dump(exclude_none=True)
    if "format" in data and data["format"] not in FORMATS:
        raise HTTPException(status_code=400, detail=f"format must be one of {FORMATS}")
    if "token" in data:
        cfg.server.token = data.pop("token") or ""
    if "port" in data:
        cfg.server.port = int(data.pop("port"))
    if "concurrency" in data:
        cfg.concurrency = max(1, min(8, int(data.pop("concurrency"))))
    if "max_playlist_items" in data:
        cfg.max_playlist_items = max(0, int(data.pop("max_playlist_items")))
    for key, value in data.items():
        if hasattr(cfg.defaults, key):
            setattr(cfg.defaults, key, value)
    STATE.save()
    return {"ok": True, "defaults": cfg.defaults.model_dump(), "restart_needed": True}


@app.post("/api/selfupdate", dependencies=[Depends(require_token)])
async def selfupdate() -> dict:
    if STATE.update["running"]:
        return STATE.update
    STATE.update = {"running": True, "detail": "starting", "at": time.time()}

    def run() -> None:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--upgrade", "yt-dlp"],
                capture_output=True,
                text=True,
                timeout=600,
            )
            STATE.update = {
                "running": False,
                "detail": (proc.stdout or proc.stderr or "ok").strip()[:400],
                "at": time.time(),
            }
        except Exception as exc:  # noqa: BLE001
            STATE.update = {"running": False, "detail": str(exc)[:400], "at": time.time()}

    threading.Thread(target=run, daemon=True).start()
    return STATE.update


# ---------------------------------------------------------------- subscriptions
@app.get("/api/subscriptions", dependencies=[Depends(require_token)])
async def list_subscriptions() -> dict:
    items = sorted(STATE.store.subscriptions.values(), key=lambda s: s.get("created_at", 0), reverse=True)
    return {"subscriptions": items}


@app.post("/api/subscriptions", dependencies=[Depends(require_token)])
async def create_subscription(body: SubscriptionIn) -> dict:
    if not body.url.strip():
        raise HTTPException(status_code=400, detail="url is required")
    try:
        found = await asyncio.to_thread(ytdl.probe, STATE.cfg, body.url)
    except ytdl.ProbeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    opts = DownloadRequest(
        targets=[body.url],
        destination=body.destination,
        format=body.format,
        quality=body.quality,
        naming=body.naming,
        normalize=body.normalize,
        smart_tags=body.smart_tags,
        split_chapters=body.split_chapters,
    ).options(STATE.cfg)
    sub = {
        "id": secrets.token_hex(5),
        "url": body.url.strip(),
        "title": body.title or found["title"],
        "destination": body.destination or STATE.cfg.defaults.destination,
        "options": opts.model_dump(),
        "interval_minutes": max(15, body.interval_minutes),
        "enabled": body.enabled,
        "created_at": time.time(),
        "last_run": None,
        "last_status": None,
        "last_new_items": 0,
        "next_run": time.time(),
    }
    STATE.store.put_subscription(sub)
    return {"subscription": sub}


@app.put("/api/subscriptions/{sub_id}", dependencies=[Depends(require_token)])
async def edit_subscription(sub_id: str, body: SubscriptionPatch) -> dict:
    sub = STATE.store.subscriptions.get(sub_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Unknown subscription")
    data = body.model_dump(exclude_none=True)
    sub.update(data)
    if "interval_minutes" in data:
        sub["interval_minutes"] = max(15, int(data["interval_minutes"]))
    opts = sub.setdefault("options", {})
    for key in ("format", "quality", "naming"):
        if key in data:
            opts[key] = data.pop(key)
    sub["options"] = opts
    STATE.store.put_subscription(sub)
    return {"subscription": sub}


@app.delete("/api/subscriptions/{sub_id}", dependencies=[Depends(require_token)])
async def delete_subscription(sub_id: str) -> dict:
    if sub_id not in STATE.store.subscriptions:
        raise HTTPException(status_code=404, detail="Unknown subscription")
    STATE.store.delete_subscription(sub_id)
    return {"ok": True}


@app.post("/api/subscriptions/{sub_id}/run", dependencies=[Depends(require_token)])
async def run_subscription(sub_id: str) -> dict:
    sub = STATE.store.subscriptions.get(sub_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Unknown subscription")
    job_id = await _run_subscription(sub, force=True)
    return {"ok": True, "job": job_id}


async def _run_subscription(sub: dict, force: bool = False) -> Optional[str]:
    opts = JobOptions.model_validate(sub.get("options") or {})
    before = len(STATE.store.history)
    job = STATE.queue.enqueue(
        sub["url"],
        sub.get("destination") or STATE.cfg.defaults.destination,
        opts,
        title=sub.get("title") or sub["url"],
        is_playlist=True,
        source="subscription",
        subscription=sub["id"],
    )
    sub["last_run"] = time.time()
    sub["last_status"] = "queued"
    sub["last_new_items"] = 0
    sub["next_run"] = time.time() + sub.get("interval_minutes", 180) * 60
    STATE.store.put_subscription(sub)
    if force:
        return job.id
    # Best-effort tally once the job settles.
    for _ in range(3600):
        current = STATE.queue.get(job.id)
        if current and current.status in ("done", "partial", "error", "cancelled"):
            sub["last_status"] = current.status
            sub["last_new_items"] = current.done_items
            STATE.store.put_subscription(sub)
            break
        await asyncio.sleep(1)
    return job.id


# ---------------------------------------------------------------- static
@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------- scheduler
async def scheduler() -> None:
    tick = 0
    while True:
        await asyncio.sleep(60)
        tick += 1
        now = time.time()
        for sub in list(STATE.store.subscriptions.values()):
            if not sub.get("enabled", True):
                continue
            if float(sub.get("next_run", 0)) > now:
                continue
            if STATE.queue.snapshot()["queued"] > 20:
                continue
            try:
                await _run_subscription(sub)
            except Exception:
                sub["last_status"] = "error"
                sub["next_run"] = now + 900
                STATE.store.put_subscription(sub)
        if tick % 60 == 0:
            try:
                await asyncio.to_thread(lib.clean_tmp, STATE.cfg)
                await asyncio.to_thread(lib.apply_retention, STATE.cfg, STATE.store)
            except Exception:
                pass


@app.on_event("startup")
async def _startup() -> None:
    asyncio.create_task(scheduler())
