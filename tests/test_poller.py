import asyncio
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace

import pytest

from inkbridge import poller


class NotifyingTransport:
    """Each connection replays messages put on `queue` until a None closes it; `fail` refuses one."""

    notifications_enabled = True

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.connects = 0
        self.fail = 0

    @asynccontextmanager
    async def notifications(self):
        self.connects += 1
        if self.fail:
            self.fail -= 1
            raise RuntimeError("refused")

        async def events():
            while (event := await self.queue.get()) is not None:
                yield event

        yield events()


class CountingBridge:
    def __init__(self, transport):
        self.transport = transport
        self.polls = 0
        self.indexed = 0
        self.feed = SimpleNamespace(observe=self.observe)
        self.text_index = SimpleNamespace(step=self.step)
        self.strokes = SimpleNamespace(step=self.no_step)

    async def observe(self):
        self.polls += 1
        return []

    async def step(self):
        self.indexed += 1
        return self.indexed % 2 == 1

    async def no_step(self):
        return False

    def prune(self):
        return 0


def settings(interval=60.0, fallback=60.0):
    return SimpleNamespace(poll_interval_s=interval, poll_fallback_s=fallback, text_index=True)


async def wait_until(cond, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.005)


async def stop(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
    monkeypatch.setattr(poller, "MIN_BACKOFF_S", 0.01)


async def test_notifications_trigger_polls_and_bursts_are_debounced():
    t = NotifyingTransport()
    bridge = CountingBridge(t)
    task = asyncio.create_task(poller.run(bridge, settings(), debounce_s=0.05))
    try:
        await wait_until(lambda: bridge.polls == 1)  # start-up / on-connect catch-up
        await asyncio.sleep(0.1)
        assert bridge.polls == 1

        for _ in range(3):
            t.queue.put_nowait({"event": "SyncComplete"})
        await wait_until(lambda: bridge.polls == 2)
        await asyncio.sleep(0.15)
        assert bridge.polls == 2  # three messages inside the debounce window, one poll
    finally:
        await stop(task)


async def test_reconnects_and_catches_up_after_drop():
    t = NotifyingTransport()
    t.fail = 1
    bridge = CountingBridge(t)
    task = asyncio.create_task(poller.run(bridge, settings(), debounce_s=0.01))
    try:
        await wait_until(lambda: t.connects == 2)  # first attempt refused, retried
        await wait_until(lambda: bridge.polls >= 1)
        polls = bridge.polls
        t.queue.put_nowait(None)  # server closes the connection
        await wait_until(lambda: t.connects == 3)
        await wait_until(lambda: bridge.polls > polls)  # reconnect triggers a catch-up poll
    finally:
        await stop(task)


async def test_falls_back_to_timer_without_notifications():
    bridge = CountingBridge(transport=SimpleNamespace(notifications_enabled=False))  # RM_NOTIFICATIONS_URL=off
    task = asyncio.create_task(poller.run(bridge, settings(interval=0.05), debounce_s=0))
    try:
        await wait_until(lambda: bridge.polls >= 3)
    finally:
        await stop(task)


async def test_safety_poll_while_connected():
    t = NotifyingTransport()
    bridge = CountingBridge(t)
    task = asyncio.create_task(poller.run(bridge, settings(interval=60, fallback=0.05), debounce_s=0))
    try:
        await wait_until(lambda: bridge.polls >= 4)
    finally:
        await stop(task)


async def test_a_failed_poll_is_tried_again_soon(monkeypatch):
    monkeypatch.setattr(poller, "MIN_RETRY_S", 0.02)
    monkeypatch.setattr(poller, "MAX_RETRY_S", 0.05)
    t = NotifyingTransport()
    bridge = CountingBridge(t)
    failures = 3

    async def observe():
        nonlocal failures
        bridge.polls += 1
        if failures:
            failures -= 1
            raise RuntimeError("429")
        return []

    bridge.feed.observe = observe
    task = asyncio.create_task(poller.run(bridge, settings(), debounce_s=0))  # both timers: 60 s
    try:
        await wait_until(lambda: bridge.polls == 4)
        await asyncio.sleep(0.15)
        assert bridge.polls == 4  # back to the timer once one went through
    finally:
        await stop(task)


async def test_the_transcriber_runs_after_each_poll(monkeypatch):
    monkeypatch.setattr(poller, "STEP_PAUSE_S", 0.01)
    bridge = CountingBridge(transport=SimpleNamespace(notifications_enabled=False))
    calls = 0

    async def step():
        nonlocal calls
        calls += 1
        return calls % 2 == 1  # one page per poll, then nothing due

    bridge.transcriber = SimpleNamespace(step=step)
    task = asyncio.create_task(poller.run(bridge, settings(interval=0.05), debounce_s=0))
    try:
        await wait_until(lambda: calls >= 3)  # at least two polls' worth of pages
    finally:
        await stop(task)


async def test_ready_once_the_database_is_open(monkeypatch, tmp_path):
    ready = tmp_path / "ready"
    ready.touch()  # left by a run before
    monkeypatch.setattr(poller, "READY_FILE", ready)
    seen = []

    async def run(bridge, settings):
        seen.append(ready.exists())

    monkeypatch.setattr(poller, "run", run)

    def refused():
        raise RuntimeError("schema too new")

    monkeypatch.setattr(poller, "get_bridge", refused)
    with suppress(RuntimeError):
        await poller.run_forever()
    assert seen == [] and not ready.exists()
    monkeypatch.setattr(poller, "get_bridge", lambda: None)
    await poller.run_forever()
    assert seen == [True]
