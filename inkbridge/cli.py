"""Command line: inkbridge push | register | screen | serve | poller. Everything else is the HTTP API (server/guide.md)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

from . import logs
from .config import get_settings


# How long open requests get to finish on shutdown: long polls on /api/changes would otherwise hold the
# process until it is killed. Their clients reconnect.
SHUTDOWN_S = 15


async def _push(args) -> None:
    from .push import sources
    from .bridge import get_bridge

    bridge = get_bridge()
    try:
        if args.source.startswith(("http://", "https://")):
            options = sources.Options(ready_selector=args.ready_selector, layout=args.layout)
            result = await bridge.pusher.push(args.title, url=args.source, options=options)
        else:
            path = Path(args.source)
            data = path.read_bytes()
            try:
                source = sources.from_bytes(data, filename=path.name)
            except sources.WrongKind:
                source = sources.from_bytes(data, "html")  # other text files are taken as HTML
            options = sources.Options(
                ready_selector=args.ready_selector if "ready_selector" in source.takes else None, layout=args.layout)
            result = await bridge.pusher.push(
                args.title, source=source, options=options, default_title=path.stem, source_ref=str(path),
            )
        print(json.dumps(asdict(result), indent=2))
    finally:
        await bridge.aclose()


async def _register(args) -> None:
    from .tablet.cloud import register_device

    token = await register_device(args.code, get_settings().rm_auth_host)
    print("Store this as RM_DEVICE_TOKEN:")
    print(token)


async def _screen(args) -> None:
    from .bridge import get_bridge

    bridge = get_bridge()
    out = Path(args.out)
    try:
        if not args.follow:
            frame = await bridge.screen.frame(timeout=args.timeout)
            out.write_bytes(frame.png)
            print(json.dumps({**frame.info(), "file": str(out)}))
            return
        async for frame in bridge.screen.frames():
            tmp = out.with_suffix(".tmp")
            tmp.write_bytes(frame.png)
            tmp.replace(out)
            print(json.dumps({**frame.info(), "file": str(out)}), flush=True)
    finally:
        await bridge.aclose()


def main(argv: list[str] | None = None) -> None:
    load_dotenv(find_dotenv(usecwd=True))
    parser = argparse.ArgumentParser(prog="inkbridge")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("push", help="render a file or URL and upload it to /Inbox")
    p.add_argument("source", help="HTML, Markdown or PDF file, or an http(s) URL")
    p.add_argument("--title")
    p.add_argument("--ready-selector")
    p.add_argument("--layout", choices=["pages", "tall"], default="pages",
                   help="PDFs: keep their pages, or join them into tall pages (see README)")
    p.set_defaults(func=_push)

    p = sub.add_parser("register", help="exchange a one-time code for a device token")
    p.add_argument("code", help="8-letter code from my.remarkable.com/device/desktop/connect")
    p.set_defaults(func=_register)

    p = sub.add_parser("screen", help="save the tablet's screen while it is shared (Screen Share)")
    p.add_argument("-o", "--out", default="screen.png")
    p.add_argument("--follow", action="store_true", help="keep the file up to date until the share ends")
    p.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for the first picture")
    p.set_defaults(func=_screen)

    p = sub.add_parser("serve", help="run the MCP + HTTP server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)

    sub.add_parser("poller", help="run the background poller")

    args = parser.parse_args(argv)
    logs.setup(logging.DEBUG if args.verbose else None)
    if args.cmd == "serve":
        import uvicorn

        # log_config=None: keep our JSON handler instead of uvicorn's own format.
        uvicorn.run("inkbridge.server.app:app", host=args.host, port=args.port, proxy_headers=True, log_config=None,
                    timeout_graceful_shutdown=SHUTDOWN_S)
    elif args.cmd == "poller":
        from .poller import main as poller_main

        poller_main()
    else:
        asyncio.run(args.func(args))


if __name__ == "__main__":
    main()
