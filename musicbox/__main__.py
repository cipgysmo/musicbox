"""Entry point: python -m musicbox"""
from __future__ import annotations

import argparse

import uvicorn

from .settings import VERSION, load_config


def main() -> None:
    parser = argparse.ArgumentParser(prog="musicbox", description="YouTube -> music library")
    parser.add_argument("--host", default=None, help="bind address")
    parser.add_argument("--port", type=int, default=None, help="bind port")
    parser.add_argument("--token", default=None, help="access token ('' disables auth)")
    parser.add_argument("--data", default=None, help="data directory")
    parser.add_argument("--reload", action="store_true", help="dev reload")
    args = parser.parse_args()

    if args.data:
        import os

        os.environ["MUSICBOX_DATA"] = args.data
    if args.host:
        import os

        os.environ["MUSICBOX_HOST"] = args.host
    if args.port:
        import os

        os.environ["MUSICBOX_PORT"] = str(args.port)
    if args.token is not None:
        import os

        os.environ["MUSICBOX_TOKEN"] = args.token

    cfg = load_config()
    print(f"musicbox {VERSION}")
    print(f"  data       : {cfg.dir().as_posix()}")
    for d in cfg.destinations:
        print(f"  destination: {d.id:<12} {d.root.as_posix()}")
    print(f"  web ui     : http://{cfg.server.host}:{cfg.server.port}")
    print(f"  webdav     : http://{cfg.server.host}:{cfg.server.port}/dav")
    if cfg.server.token:
        print(f"  token      : {cfg.server.token}")
    else:
        print("  token      : (auth disabled)")

    uvicorn.run(
        "musicbox.app:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=args.reload,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
