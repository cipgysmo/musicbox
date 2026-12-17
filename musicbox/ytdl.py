"""yt-dlp integration: probing, option building, progress reporting."""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Callable, List, Optional

import yt_dlp
from yt_dlp.postprocessor import PostProcessor

from .destinations import ensure_root
from .settings import DEFAULT_QUALITY, Config, Destination, find_ffmpeg

FFMPEG = find_ffmpeg()

# Friendly {tokens} -> yt-dlp output-template fields.
# yt-dlp uses COMMA-separated fallbacks ("%(artist,uploader)s"); a pipe is not supported.
FIELD_MAP = {
    "title": "%(title)s",
    "artist": "%(artist,uploader)s",
    "album": "%(album,playlist_title,uploader)s",
    "year": "%(year,release_year,upload_year)s",
    "track": "%(track,playlist_index)s",
    "id": "%(id)s",
    "uploader": "%(uploader)s",
    "playlist": "%(playlist_title,uploader)s",
    "autonumber": "%(autonumber)s",
    "ext": "%(ext)s",
}

TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")

# Formats that can actually carry embedded cover art (yt-dlp errors out otherwise).
ART_CAPABLE = {"m4a", "mp3", "opus", "flac", "copy"}

FORMAT_SPECS = {
    #  fmt:   (source format selector,           extract codec, format_sort)
    # NOTE: yt-dlp only accepts field[:detail] sort specs; bare names like "aac" are rejected.
    "m4a": ("bestaudio[ext=m4a]/bestaudio/best", "aac", ["ext:m4a", "vcodec:none", "br"]),
    "mp3": ("bestaudio/best", "mp3", ["vcodec:none", "br"]),
    "opus": ("bestaudio[acodec=opus]/bestaudio/best", "opus", ["ext:webm", "vcodec:none", "br"]),
    "flac": ("bestaudio/best", "flac", ["vcodec:none", "br"]),
    "wav": ("bestaudio/best", "wav", ["vcodec:none", "br"]),
    "copy": ("bestaudio/best", None, ["ext:m4a", "vcodec:none", "br"]),
}


class ProbeError(Exception):
    pass


def looks_like_url(text: str) -> bool:
    return bool(re.match(r"^(https?://|www\.)", (text or "").strip(), re.I))


def to_outtmpl(naming: str) -> str:
    """Turn '{artist}/{album}/{title}' into a yt-dlp output template."""
    text = (naming or "").strip().strip("/\\")
    if not text:
        text = "%(title)s"
    text = text.replace("%", "%%")
    text = TOKEN_RE.sub(lambda m: FIELD_MAP.get(m.group(1), f"%({m.group(1)})s"), text)
    if not text.endswith(".%(ext)s"):
        text = text + ".%(ext)s"
    return text


class MetadataPP(PostProcessor):
    """Fill in artist/album/track/date so tags are useful on iPhone and iPod.

    yt-dlp expects a (files_to_delete, info_dict) tuple from a postprocessor.
    """

    def run(self, info: dict) -> tuple:
        info.setdefault("uploader", info.get("channel") or info.get("uploader_id") or "")
        if not info.get("artist"):
            info["artist"] = info.get("uploader") or "Unknown Artist"
        if not info.get("album"):
            info["album"] = info.get("playlist_title") or info.get("uploader") or "Singles"
        if not info.get("title"):
            info["title"] = info.get("fulltitle") or info.get("id") or "Untitled"
        if not info.get("track") and info.get("playlist_index"):
            info["track"] = info["playlist_index"]
        if not info.get("date") and info.get("upload_date"):
            raw = str(info["upload_date"])
            if len(raw) == 8:
                info["date"] = f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
        return None, info


class RecordPP(PostProcessor):
    """Runs last in the chain: reports the finished file (path + tags) back to the job."""

    def __init__(self, extractor, callback):
        super().__init__(extractor)
        self._callback = callback

    def run(self, info: dict) -> tuple:
        try:
            if info.get("filepath"):
                self._callback(info)
        except Exception:  # never break a download over bookkeeping
            pass
        return None, info


def _clean(msg: str) -> str:
    return re.sub(r"\s+", " ", (msg or "").strip())[:400]


class _Logger:
    def __init__(self, sink: Callable[[str, str], None]):
        self._sink = sink

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        self._sink("info", _clean(msg))

    def info(self, msg: str) -> None:
        self._sink("info", _clean(msg))

    def warning(self, msg: str) -> None:
        self._sink("warn", _clean(msg))

    def error(self, msg: str) -> None:
        text = _clean(msg)
        if "Deprecated Feature" in text:
            self._sink("warn", text)
            return
        self._sink("error", text)


def base_opts(cfg: Config) -> dict:
    opts: dict = {
        "quiet": True,
        "noprogress": True,
        "no_warnings": False,
        "cachedir": str(cfg.dir() / "yt-cache"),
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "writeinfojson": False,
        "ignoreconfig": True,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = str(Path(FFMPEG).parent)
    return opts


def probe(cfg: Config, target: str, search_limit: int = 10) -> dict:
    """Resolve a URL (or plain text search) into a title + track list."""
    target = (target or "").strip()
    if not target:
        raise ProbeError("Nothing to look up.")
    is_search = not looks_like_url(target)
    url = target
    if is_search:
        url = f"ytsearch{max(1, min(search_limit, 25))}:{target}"

    opts = base_opts(cfg)
    opts.update(
        {
            "skip_download": True,
            "extract_flat": True,
            "noplaylist": False,
            "playlist_items": "1:2000",
            "logger": _Logger(lambda lvl, m: None),
        }
    )
    if cfg.defaults.cookiefile:
        opts["cookiefile"] = cfg.defaults.cookiefile
    if cfg.defaults.cookies_browser:
        opts["cookiesfrombrowser"] = (cfg.defaults.cookies_browser,)
    if cfg.ytdlp_extra_args:
        opts["extra_args"] = list(cfg.ytdlp_extra_args)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
    except yt_dlp.utils.DownloadError as exc:
        raise ProbeError(_clean(str(exc))) from exc
    except Exception as exc:  # noqa: BLE001 - surface anything odd to the UI
        raise ProbeError(f"{type(exc).__name__}: {_clean(str(exc))}") from exc

    if info is None:
        raise ProbeError("No results.")

    entries: List[dict] = []
    if info.get("_type") == "playlist":
        raw_entries = [e for e in (info.get("entries") or []) if e]
        for idx, e in enumerate(raw_entries, start=1):
            entries.append(
                {
                    "index": idx,
                    "id": e.get("id"),
                    "title": e.get("title") or e.get("id") or "?",
                    "duration": e.get("duration"),
                    "url": e.get("url") or e.get("webpage_url"),
                    "channel": e.get("channel") or e.get("uploader"),
                }
            )
        title = info.get("title") or info.get("id") or "Playlist"
        is_playlist = len(entries) != 1 or not is_search
    else:
        entries = [
            {
                "index": 1,
                "id": info.get("id"),
                "title": info.get("title") or info.get("id"),
                "duration": info.get("duration"),
                "url": info.get("webpage_url") or info.get("url"),
                "channel": info.get("channel") or info.get("uploader"),
            }
        ]
        title = info.get("title") or info.get("id") or "Track"
        is_playlist = False

    total = sum(float(e.get("duration") or 0) for e in entries)
    return {
        "requested_url": url,
        "is_playlist": is_playlist,
        "is_search": is_search,
        "title": title,
        "uploader": info.get("uploader") or info.get("channel"),
        "count": len(entries),
        "duration_total": total,
        "entries": entries[:2000],
    }


def build_opts(
    cfg: Config,
    dest: Destination,
    *,
    fmt: str,
    quality: str,
    naming: str,
    normalize: bool,
    smart_tags: bool,
    embed_thumbnail: bool,
    split_chapters: bool,
    skip_existing: bool,
    playlist_items: Optional[str],
    log: Callable[[str, str], None],
    progress: Callable[[dict], None],
) -> dict:
    fmt = fmt if fmt in FORMAT_SPECS else "m4a"
    src_fmt, codec, sort = FORMAT_SPECS[fmt]
    quality = str(quality or DEFAULT_QUALITY.get(fmt, "0"))

    root = ensure_root(dest)
    opts = base_opts(cfg)
    opts.update(
        {
            "logger": _Logger(log),
            "paths": {"home": str(root), "temp": str(root / ".musicbox-tmp")},
            "outtmpl": {"default": to_outtmpl(naming)},
            "windowsfilenames": True,
            "trim_file_name": 200,
            "ignoreerrors": "only_download",
            "overwrites": True,
            "format": src_fmt,
            "format_sort": sort,
            "progress_hooks": [progress],
        }
    )
    if skip_existing:
        opts["download_archive"] = str(cfg.archive_path(dest.id))
    if playlist_items:
        opts["playlist_items"] = playlist_items
    if cfg.defaults.cookiefile:
        opts["cookiefile"] = cfg.defaults.cookiefile
    if cfg.defaults.cookies_browser:
        opts["cookiesfrombrowser"] = (cfg.defaults.cookies_browser,)

    pps: list = []
    if codec:
        pps.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": quality,
            }
        )
    if normalize:
        pps.append({"key": "FFmpegNormalize", "preferred_dynamic_range": 12})
    # Order matters: FFmpegMetadata re-muxes and will drop an embedded cover if it runs last.
    pps.append({"key": "FFmpegMetadata", "add_chapters": True})
    if embed_thumbnail:
        if fmt in ART_CAPABLE:
            opts["writethumbnail"] = True
            pps.append({"key": "FFmpegThumbnailsConvertor", "format": "jpg"})
            pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
        else:
            log("warn", f"{fmt} cannot hold cover art - skipping thumbnail embedding")
    opts["postprocessors"] = pps

    if smart_tags:
        # "Artist - Title" in the YouTube title becomes real tags.
        opts["parse_metadata"] = [r"title:(?P<artist>.+?)\s[-–—|]\s(?P<title>.+)"]

    if split_chapters:
        opts["split_chapters"] = True
        opts["embed_chapters"] = True

    if cfg.ytdlp_extra_args:
        opts["extra_args"] = list(cfg.ytdlp_extra_args)
    return opts


def make_progress_hook(
    on_progress: Callable[[dict], None], cancelled: Callable[[], bool]
) -> Callable[[dict], None]:
    """Progress hook that also honours cancel requests."""

    def hook(data: dict) -> None:
        if cancelled():
            raise yt_dlp.utils.DownloadCancelled("cancelled by user")
        status = data.get("status")
        info = data.get("info_dict") or {}
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        downloaded = data.get("downloaded_bytes") or 0
        payload = {
            "status": status,
            "video_id": info.get("id"),
            "title": info.get("title") or info.get("fulltitle"),
            "index": info.get("playlist_index"),
            "count": info.get("n_entries") or info.get("playlist_count"),
            "downloaded": downloaded,
            "total": total,
            "percent": round(downloaded / total * 100, 1) if total else None,
            "speed": data.get("speed"),
            "eta": data.get("eta"),
            "filename": data.get("filename"),
            "at": time.time(),
        }
        on_progress(payload)

    return hook
