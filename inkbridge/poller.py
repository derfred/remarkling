"""Background loop: record what changed when the reMarkable cloud says something synced, and keep
the text index up to date.

The cloud's notifications websocket wakes the loop: every sync (the tablet's, or a root swap by any
other client) sends one message. A slow timer (POLL_FALLBACK_S) covers lost messages. Without a
websocket (RM_NOTIFICATIONS_URL=off, or while reconnecting) it polls every
POLL_INTERVAL_S instead. Old events are pruned once a day.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import time
from pathlib import Path

from . import logs
from .config import Settings, get_settings
from .bridge import InkBridge, get_bridge

log = logging.getLogger("inkbridge.poller")

# One sync can send several messages; wait for them to settle.
DEBOUNCE_S = 2.0
MIN_BACKOFF_S = 1.0
MAX_BACKOFF_S = 300.0
# Between documents the text index reads, to leave room for everything else.
INDEX_PAUSE_S = 0.2
# A connection that stayed up this long resets the reconnect backoff.
STABLE_S = 60.0


# Exists while the poller runs: its readiness probe, so a rollout waits for it (deploy/jsonnet).
READY_FILE = Path(tempfile.gettempdir()) / "poller-ready"


class Listener:
    """Keeps the notifications websocket open, setting `wake` on every message and on (re)connect."""

    def __init__(self, transport, wake: asyncio.Event):
        self.transport = transport
        self.wake = wake
        self.connected = False

    async def run(self) -> None:
        backoff = MIN_BACKOFF_S
        while True:
            started = time.monotonic()
            try:
                async with self.transport.notifications() as events:
                    self.connected = True
                    log.info("notifications connected")
                    self.wake.set()  # catch up on anything synced while disconnected
                    async for event in events:
                        kind = str(event.get("event", ""))
                        extra = {
                            "event": event.get("event"),
                            "source_device": event.get("sourceDeviceDesc"),
                            "source_device_id": event.get("sourceDeviceID"),
                        }
                        if kind != "SyncComplete":  # rare, and still being learnt: keep every attribute
                            extra["attributes"] = {k: v for k, v in event.items() if k != "data"}
                            extra["data_bytes"] = len(event.get("data", ""))
                        log.info("notification received", extra=extra)
                        if "data" in event:
                            log.debug("notification data", extra={"event": kind, "data": event["data"][:4000]})
                        # Screen share signalling (ScreenshareMessage, ...) comes in bursts and syncs nothing.
                        if not kind.startswith("Screenshare"):
                            self.wake.set()
                log.info("notifications closed")
            except Exception as e:
                log.warning("notifications unavailable", extra={"error": str(e), "error_type": type(e).__name__})
            self.connected = False
            if time.monotonic() - started >= STABLE_S:
                backoff = MIN_BACKOFF_S
            log.info("notifications reconnecting; polling meanwhile", extra={"backoff_s": backoff})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)


async def run(bridge: InkBridge, settings: Settings, debounce_s: float = DEBOUNCE_S) -> None:
    wake = asyncio.Event()
    wake.set()  # observe once on start
    transport = bridge.transport
    listener = Listener(transport, wake) if transport.notifications_enabled else None
    tasks = [asyncio.create_task(listener.run())] if listener else []
    index_due = asyncio.Event()
    if settings.text_index:
        tasks.append(asyncio.create_task(run_index(bridge, index_due)))
    if listener:
        log.info("poller started", extra={"mode": "notifications", "poll_every_s": settings.poll_fallback_s})
    else:
        log.info("poller started", extra={"mode": "polling", "poll_every_s": settings.poll_interval_s})
    last_prune = 0.0
    try:
        while True:
            connected = listener is not None and listener.connected
            timeout = settings.poll_fallback_s if connected else settings.poll_interval_s
            try:
                await asyncio.wait_for(wake.wait(), timeout)
                await asyncio.sleep(debounce_s)
                trigger = "wake"
            except TimeoutError:
                trigger = "timer"
            wake.clear()
            try:
                started = time.monotonic()
                fetches = getattr(transport, "blob_fetches", 0)
                events = await bridge.feed.observe()
                log.info("poll finished", extra={
                    "trigger": trigger,
                    "events": len(events),
                    "new_ink": sum(e["kind"] == "ink" for e in events),
                    "blob_fetches": getattr(transport, "blob_fetches", 0) - fetches,
                    "duration_s": round(time.monotonic() - started, 3),
                })
                index_due.set()
                if time.time() - last_prune > 86400:
                    log.info("old events pruned", extra={"count": bridge.prune()})
                    last_prune = time.time()
            except Exception:
                log.exception("poll failed")
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def run_index(bridge: InkBridge, due: asyncio.Event) -> None:
    """Bring the text index up to date after each poll, a document at a time."""
    while True:
        await due.wait()
        due.clear()
        count = 0
        try:
            while await bridge.text_index.step():
                count += 1
                await asyncio.sleep(INDEX_PAUSE_S)
        except Exception:
            log.exception("text indexing stopped until the next poll")
        if count:
            log.info("text indexed", extra={"documents": count})


async def run_forever() -> None:
    READY_FILE.unlink(missing_ok=True)
    bridge = get_bridge()  # opens (and migrates) the database: a poller that cannot use it does not start
    READY_FILE.touch()
    await run(bridge, get_settings())


def main() -> None:
    logs.setup()
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
