"""Minimal WebDAV endpoint so the iOS Files app (and any WebDAV client) can pull music directly.

Layout: /dav/<destination-id>/<path>
Supports: OPTIONS, PROPFIND (Depth 0/1), GET, HEAD, DELETE.
"""
from __future__ import annotations

import mimetypes
import os
import re
from datetime import datetime, timezone
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote
from xml.etree import ElementTree as ET

from fastapi import Depends, FastAPI, Request, Response
from starlette.responses import StreamingResponse

from .destinations import safe_join
from .library import AUDIO_EXT, SKIP_DIRS
from .settings import Config

DAV_NS = "DAV:"


def _http_date(ts: float) -> str:
    return formatdate(timeval=ts, usegmt=True)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _href(dest_id: str, rel: str, is_dir: bool) -> str:
    parts = [quote(p) for p in ["dav", dest_id] + [x for x in rel.split("/") if x]]
    href = "/" + "/".join(parts)
    return href + "/" if is_dir and not href.endswith("/") else href


def _propfind_xml(items: list[tuple[str, Path, bool]]) -> str:
    ET.register_namespace("d", DAV_NS)
    root = ET.Element(f"{{{DAV_NS}}}multistatus")
    for href, path, is_dir in items:
        resp = ET.SubElement(root, f"{{{DAV_NS}}}response")
        ET.SubElement(resp, f"{{{DAV_NS}}}href").text = href
        propstat = ET.SubElement(resp, f"{{{DAV_NS}}}propstat")
        prop = ET.SubElement(propstat, f"{{{DAV_NS}}}prop")
        try:
            st = path.stat()
        except OSError:
            ET.SubElement(propstat, f"{{{DAV_NS}}}status").text = "HTTP/1.1 404 Not Found"
            continue
        ET.SubElement(prop, f"{{{DAV_NS}}}displayname").text = path.name
        rt = ET.SubElement(prop, f"{{{DAV_NS}}}resourcetype")
        if is_dir:
            ET.SubElement(rt, f"{{{DAV_NS}}}collection")
            ET.SubElement(prop, f"{{{DAV_NS}}}getcontenttype").text = "httpd/unix-directory"
        else:
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            ET.SubElement(prop, f"{{{DAV_NS}}}getcontenttype").text = ctype
            ET.SubElement(prop, f"{{{DAV_NS}}}getcontentlength").text = str(st.st_size)
        ET.SubElement(prop, f"{{{DAV_NS}}}getlastmodified").text = _http_date(st.st_mtime)
        ET.SubElement(prop, f"{{{DAV_NS}}}creationdate").text = _iso(st.st_ctime)
        ET.SubElement(propstat, f"{{{DAV_NS}}}status").text = "HTTP/1.1 200 OK"
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(
        root, encoding="unicode"
    )


def _virtual_root_items(cfg: Config) -> list[tuple[str, Path, bool]]:
    items = []
    for dest in cfg.destinations:
        root = dest.root
        if root.is_dir():
            items.append((_href(dest.id, "", True), root, True))
    return items


def _resolve(cfg: Config, web_path: str) -> tuple[Optional[str], Optional[Path]]:
    parts = [p for p in unquote(web_path).split("/") if p]
    if not parts:
        return None, None
    dest = cfg.get_destination(parts[0])
    if dest.id != parts[0]:
        return None, None
    rel = "/".join(parts[1:])
    try:
        return dest.id, safe_join(dest.root, rel)
    except ValueError:
        return None, None


def file_response(
    path: Path, request: Request, *, download: bool = False, chunk: int = 256 * 1024
) -> Response:
    """Serve a file with Range support (needed for audio seeking in Safari/Files)."""
    if not path.is_file():
        return Response(status_code=404)
    size = path.stat().st_size
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    start, end = 0, size - 1
    status = 200
    range_header = request.headers.get("range")
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if m:
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
    headers = {
        "Content-Length": str(end - start + 1),
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Last-Modified": _http_date(path.stat().st_mtime),
    }
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{os.path.basename(path)}"'
    else:
        headers["Content-Disposition"] = f'inline; filename="{os.path.basename(path)}"'

    def reader():
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                block = fh.read(min(chunk, remaining))
                if not block:
                    break
                remaining -= len(block)
                yield block

    return StreamingResponse(reader(), status_code=status, media_type=ctype, headers=headers)


def install_webdav(app: FastAPI, cfg: Config, auth_dep=None) -> None:
    deps = [Depends(auth_dep)] if auth_dep is not None else []

    @app.options("/dav")
    @app.options("/dav/{web_path:path}")
    async def dav_options(request: Request, web_path: str = "") -> Response:
        # OPTIONS stays open so clients can discover DAV support before authenticating.
        return Response(
            status_code=200,
            headers={
                "DAV": "1",
                "Allow": "OPTIONS, PROPFIND, GET, HEAD, DELETE",
                "MS-Author-Via": "DAV",
            },
        )

    @app.api_route("/dav", methods=["PROPFIND", "GET", "HEAD"], dependencies=deps)
    @app.api_route(
        "/dav/{web_path:path}",
        methods=["PROPFIND", "GET", "HEAD", "DELETE", "MKCOL"],
        dependencies=deps,
    )
    async def dav(request: Request, web_path: str = "") -> Response:
        method = request.method
        dest_id, path = _resolve(cfg, web_path)
        if dest_id is None or path is None:
            if method == "PROPFIND" and not [p for p in unquote(web_path).split("/") if p]:
                body = _propfind_xml(_virtual_root_items(cfg))
                return Response(body, media_type="application/xml; charset=utf-8", status_code=207)
            return Response("Not found", status_code=404)

        if method == "PROPFIND":
            if not path.exists():
                return Response("Not found", status_code=404)
            depth = request.headers.get("depth", "1")
            items: list[tuple[str, Path, bool]] = [(_href(dest_id, _rel(cfg, dest_id, path), path.is_dir()), path, path.is_dir())]
            if path.is_dir() and depth != "0":
                for entry in sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                    if entry.name.startswith(".") or entry.name in SKIP_DIRS:
                        continue
                    rel = _rel(cfg, dest_id, entry)
                    items.append((_href(dest_id, rel, entry.is_dir()), entry, entry.is_dir()))
            return Response(
                _propfind_xml(items),
                media_type="application/xml; charset=utf-8",
                status_code=207,
            )

        if method in ("GET", "HEAD"):
            return file_response(path, request)

        if method == "DELETE":
            try:
                if path.is_dir():
                    return Response("Directory delete refused", status_code=403)
                path.unlink()
                return Response(status_code=204)
            except FileNotFoundError:
                return Response("Not found", status_code=404)
            except OSError as exc:
                return Response(str(exc), status_code=500)

        return Response("Method not allowed", status_code=405)


def _rel(cfg: Config, dest_id: str, path: Path) -> str:
    root = cfg.get_destination(dest_id).root
    try:
        rel = path.relative_to(root).as_posix()
        return "" if rel == "." else rel
    except ValueError:
        return ""
