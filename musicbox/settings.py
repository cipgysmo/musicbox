"""Configuration for musicbox.

Layered: built-in defaults -> config.yaml (in the data dir) -> environment variables.
Environment variables always win, which is what TrueNAS custom-app form fields set.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import threading
from pathlib import Path
from typing import List, Optional

import yaml
from pydantic import BaseModel, Field, field_validator

APP_NAME = "musicbox"
VERSION = "0.1.0"
DEFAULT_PORT = 8756

# Output audio formats. "copy" keeps whatever YouTube served (m4a, or opus/webm).
FORMATS = ("m4a", "mp3", "opus", "flac", "wav", "copy")

DEFAULT_NAMING = "{artist}/{album}/{title}"

DEFAULT_QUALITY = {
    "m4a": "192",
    "mp3": "192",
    "opus": "128",
    "flac": "0",
    "wav": "0",
    "copy": "0",
}

BROWSERS = ("", "safari", "chrome", "chromium", "edge", "firefox", "brave")


def expand(path: str) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(str(path or "")))).resolve()


def _env(name: str, default=None):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v


def _env_bool(name: str, default: bool) -> bool:
    v = _env(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name))
    except (TypeError, ValueError):
        return default


class SMBConfig(BaseModel):
    """Optional managed mount for a share. Needs CAP_SYS_ADMIN inside a container."""

    url: str = ""  # //host/share, smb://host/share, or //host/share/subdir
    user: str = ""
    password: str = ""
    auto_mount: bool = True

    @field_validator("url")
    @classmethod
    def _norm(cls, v: str) -> str:
        return (v or "").strip()


class Destination(BaseModel):
    id: str
    name: str
    path: str
    smb: Optional[SMBConfig] = None
    enabled: bool = True
    # Delete the server-side copy N days after download (0 = keep forever).
    retention_days: int = 0

    @property
    def root(self) -> Path:
        return expand(self.path)


class Defaults(BaseModel):
    destination: str = "music"
    format: str = "m4a"
    quality: str = "192"
    naming: str = DEFAULT_NAMING
    normalize: bool = False
    smart_tags: bool = True
    embed_thumbnail: bool = True
    split_chapters: bool = False
    skip_existing: bool = True
    cookies_browser: str = ""
    cookiefile: str = ""


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    token: str = ""  # empty disables auth (fine when bound to loopback only)


class Config(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    defaults: Defaults = Field(default_factory=Defaults)
    destinations: List[Destination] = Field(default_factory=list)
    library_dir: str = "~/Music/musicbox"
    data_dir: str = "~/.local/share/musicbox"
    concurrency: int = 2
    max_playlist_items: int = 0  # 0 = unlimited
    retries_per_job: int = 2  # whole-job retries for transient YouTube/network errors
    ytdlp_extra_args: List[str] = Field(default_factory=list)

    def dir(self) -> Path:
        return expand(self.data_dir)

    def archive_path(self, dest_id: str) -> Path:
        p = self.dir() / "archive"
        p.mkdir(parents=True, exist_ok=True)
        return p / f"{dest_id}.txt"

    def get_destination(self, dest_id: str | None) -> Destination:
        dest_id = dest_id or self.defaults.destination
        for d in self.destinations:
            if d.id == dest_id:
                return d
        if self.destinations:
            return self.destinations[0]
        return Destination(id="music", name="Music", path=self.library_dir)

    def destination_ids(self) -> List[str]:
        return [d.id for d in self.destinations]


_LOCK = threading.RLock()


def config_path() -> Path:
    env = os.environ.get("MUSICBOX_CONFIG")
    if env:
        return expand(env)
    data = expand(_env("MUSICBOX_DATA", "~/.local/share/musicbox"))
    return data / "config.yaml"


def _parse_destinations(raw: str) -> List[Destination]:
    """MUSICBOX_DESTINATIONS accepts JSON, or 'id=Name=/path' entries separated by ';'."""
    raw = (raw or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        return [Destination.model_validate(d) for d in json.loads(raw)]
    out: List[Destination] = []
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split("=")
        if len(parts) == 3:
            did, name, path = parts
        elif len(parts) == 2:
            did, path = parts
            name = Path(path).name
        else:
            did, name, path = f"dest{len(out) + 1}", Path(chunk).name, chunk
        out.append(Destination(id=did.strip(), name=name.strip(), path=path.strip()))
    return out


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    with _LOCK:
        if path.exists():
            raw = yaml.safe_load(path.read_text() or "{}") or {}
            cfg = Config.model_validate(raw)
            dirty = False
        else:
            cfg = _bootstrap()
            dirty = True

        # ---- environment overrides (TrueNAS custom-app form fields) ----
        data_dir = _env("MUSICBOX_DATA")
        if data_dir:
            cfg.data_dir = data_dir
            dirty = True
        library = _env("MUSICBOX_LIBRARY")
        if library:
            cfg.library_dir = library
        host = _env("MUSICBOX_HOST")
        if host:
            cfg.server.host = host
        cfg.server.port = _env_int("MUSICBOX_PORT", cfg.server.port)
        token = _env("MUSICBOX_TOKEN")
        if token is not None:
            cfg.server.token = token
        cfg.concurrency = max(1, _env_int("MUSICBOX_CONCURRENCY", cfg.concurrency))
        cfg.max_playlist_items = max(0, _env_int("MUSICBOX_MAX_ITEMS", cfg.max_playlist_items))
        for key, env in (
            ("format", "MUSICBOX_FORMAT"),
            ("quality", "MUSICBOX_QUALITY"),
            ("naming", "MUSICBOX_NAMING"),
            ("cookies_browser", "MUSICBOX_COOKIES_BROWSER"),
            ("cookiefile", "MUSICBOX_COOKIEFILE"),
            ("destination", "MUSICBOX_DESTINATION"),
        ):
            v = _env(env)
            if v is not None:
                setattr(cfg.defaults, key, v)
        for key, env in (
            ("normalize", "MUSICBOX_NORMALIZE"),
            ("smart_tags", "MUSICBOX_SMART_TAGS"),
            ("embed_thumbnail", "MUSICBOX_EMBED_THUMBNAIL"),
            ("skip_existing", "MUSICBOX_SKIP_EXISTING"),
            ("split_chapters", "MUSICBOX_SPLIT_CHAPTERS"),
        ):
            if _env(env) is not None:
                setattr(cfg.defaults, key, _env_bool(env, getattr(cfg.defaults, key)))

        extra = _parse_destinations(_env("MUSICBOX_DESTINATIONS", ""))
        if extra:
            cfg.destinations = extra
            dirty = True
        if library:
            existing = next((d for d in cfg.destinations if d.id == "music"), None)
            if existing is None:
                cfg.destinations.insert(
                    0, Destination(id="music", name="Music share", path=library)
                )
                dirty = True
            elif expand(existing.path) != expand(library):
                # The env var is authoritative: point the default destination at it.
                existing.path = library
                dirty = True

        # Destination ids must be unique or the archive/history keys collide.
        seen: set[str] = set()
        for d in cfg.destinations:
            candidate = d.id
            suffix = 2
            while candidate in seen:
                candidate = f"{d.id}-{suffix}"
                suffix += 1
            if candidate != d.id:
                d.id = candidate
                dirty = True
            seen.add(candidate)
        if not cfg.destinations:
            cfg.destinations = [Destination(id="music", name="Music", path=cfg.library_dir)]
        if cfg.defaults.destination not in cfg.destination_ids():
            cfg.defaults.destination = cfg.destinations[0].id
            dirty = True

        # A non-loopback bind with no token would expose the whole library.
        if not cfg.server.token and cfg.server.host not in ("127.0.0.1", "localhost", "::1"):
            cfg.server.token = secrets.token_urlsafe(24)
            dirty = True
            print(
                f"[musicbox] MUSICBOX_TOKEN is unset and the app is bound to {cfg.server.host}; "
                f"generated token: {cfg.server.token}"
            )

        if dirty:
            save_config(cfg, path)
        return cfg


def _bootstrap() -> Config:
    cfg = Config()
    cfg.data_dir = expand("~/.local/share/musicbox").as_posix()
    cfg.library_dir = "~/Music/musicbox"
    cfg.destinations = [Destination(id="music", name="Music", path="~/Music/musicbox")]
    cfg.defaults.destination = "music"
    return cfg


def save_config(cfg: Config, path: Path | None = None) -> None:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump(mode="json")
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)


def find_ffmpeg() -> str:
    for cand in ("ffmpeg", "/usr/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        p = shutil.which(cand) or (cand if Path(cand).exists() else None)
        if p:
            return str(p)
    return ""
