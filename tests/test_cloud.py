import asyncio
import json
import time
from http import HTTPStatus
from types import SimpleNamespace

import httpx
import pytest
from websockets.asyncio.server import serve

from inkbridge.tablet import cloud as cloud_module
from inkbridge.tablet import staleness
from inkbridge.tablet.cloud import (
    KNOWN,
    RETRY_AFTER_S,
    CloudError,
    Entry,
    Index,
    RateLimited,
    Root,
    crc32c,
    default_notifications_url,
    parse_notification,
    parse_retry_after,
    sha256,
)
from inkbridge.store import SQLiteStore
from fakes import Client, FakeCloud
from rmfixtures import sample_pdf


def test_crc32c_known_vector():
    assert crc32c(b"123456789") == 0xE3069283


def test_index_roundtrip_schema4():
    idx = Index("4", [Entry("ab" * 32, "0", "u.pdf", 0, 10), Entry("cd" * 32, "0", "u.content", 0, 5)])
    data = idx.serialize("u")
    assert data.splitlines()[:2] == [b"4", b"0:u:2:15"]
    again = Index.parse(data)
    assert [e.id for e in again.entries] == ["u.content", "u.pdf"]
    assert idx.hash(data) == sha256(data)


def test_index_schema3_hash_is_hash_of_entry_hashes():
    idx = Index("3", [Entry("11" * 32, "0", "b", 0, 1), Entry("22" * 32, "0", "a", 0, 1)])
    data = idx.serialize()
    assert data.splitlines()[0] == b"3"
    assert idx.hash(data) == sha256(bytes.fromhex("22" * 32) + bytes.fromhex("11" * 32))


@pytest.fixture
def cloud():
    fake = FakeCloud()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return fake, Client("device", "https://auth.test", "https://sync.test", client=client)


async def test_upload_list_download_move(cloud):
    fake, t = cloud
    pdf = sample_pdf()
    u = await t.upload_pdf(pdf, "Spec · rm-abcdef", "Inbox")
    inbox = await t.listed("Inbox")
    assert [(d.uuid, d.name) for d in inbox] == [(u, "Spec · rm-abcdef")]

    assert await t.file(u, ".pdf") == pdf
    assert json.loads(await t.file(u, ".content"))["fileType"] == "pdf"

    fake.conflict_next = True  # first commit attempt loses a race and is retried
    await t.move(u, "Outbox")
    assert await t.listed("Inbox") == []
    outbox = await t.listed("Outbox")
    assert outbox[0].uuid == u and outbox[0].version != inbox[0].version
    # Folders are created once and reused.
    folders = [e for e in Index.parse(fake.blobs[fake.root]).entries]
    assert len(folders) == 3  # Inbox, Outbox, the document


async def test_upload_a_document_s_files_as_a_new_document(cloud):
    from rmfixtures import line, rm_page, rmdoc

    fake, t = cloud
    source = rmdoc(sample_pdf(), [rm_page([line([(0, 300), (10, 310)])])], name="Old name", parent="elsewhere")
    source.files[f"{source.uuid}.local"] = b"{}"
    files = {n[len(source.uuid):]: b for n, b in source.files.items()}
    u = await t.upload_document(files, "Spec · rm-abcdef", "Inbox", metadata=source.metadata)
    assert u != source.uuid
    [remote] = await t.listed("Inbox")
    assert (remote.uuid, remote.name) == (u, "Spec · rm-abcdef")
    assert remote.pages == source.ink_pages()  # the cloud reports the same strokes hashes
    page = f"/{source.page_ids()[0]}.rm"
    assert await t.file(u, ".pdf") == source.pdf and json.loads(await t.file(u, ".content")) == source.content
    assert await t.file(u, page) == source.rm_file(source.page_ids()[0])
    _, index, meta = (await t.entries())[1][u]
    assert meta["type"] == "DocumentType" and meta["parent"] != "elsewhere"
    assert index.get(f"{u}.local") is None


async def test_server_and_network_errors_are_retried(cloud):
    fake, t = cloud
    t.retry_delays = (0, 0)
    inner = fake.handler
    failures = {"left": 2}

    def flaky(request):
        if request.url.path.startswith("/sync/v3/files/") and request.method == "PUT" and failures["left"]:
            failures["left"] -= 1
            if failures["left"]:
                return httpx.Response(503)
            raise httpx.ConnectError("reset")
        return inner(request)

    t.client = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    assert failures["left"] == 0 and [d.uuid for d in await t.listed("Inbox")] == [u]

    t.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)
                                                               if not r.url.path.endswith("/user/new") else inner(r)))
    with pytest.raises(CloudError, match="503"):
        await t.listed("Inbox")  # gives up after the retries


async def test_user_token_refreshes_on_401(cloud):
    fake, t = cloud
    calls = {"n": 0}
    inner = fake.handler

    def flaky(request):
        if request.url.path == "/sync/v4/root" and calls["n"] == 0:
            calls["n"] += 1
            return httpx.Response(401)
        return inner(request)

    t.client = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    await t.listed("Inbox")
    assert fake.user_token_calls == 2


async def test_writes_v4_root_and_v3_doc_indexes():
    fake = FakeCloud(schema="3")  # a legacy root is upgraded on the first write
    t = Client("device", "https://auth.test", "https://sync.test",
                       client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")

    root_data = fake.blobs[fake.root]
    root = Index.parse(root_data)
    assert root_data.splitlines()[:2] == [b"4", f"0:.:2:{sum(e.size for e in root.entries)}".encode()]
    assert fake.root == sha256(root_data)

    entry = Index.parse(root_data).get(u)
    doc_data = fake.blobs[entry.hash]
    doc_index = Index.parse(doc_data)
    assert doc_data.splitlines()[0] == b"3"
    assert entry.hash == doc_index.hash(doc_data)  # hash of the sorted file hashes
    assert entry.hash != sha256(doc_data)


async def test_lists_root_entries_typed_zero(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    # Rewrite the root the way rmapi does for v4: entries typed "0" instead of "80000000".
    root = Index.parse(fake.blobs[fake.root])
    root.entries = [Entry(e.hash, "0", e.id, e.subfiles, e.size) for e in root.entries]
    data = root.serialize(".")
    fake.root = sha256(data)
    fake.blobs[fake.root] = data
    t._doc_cache.clear()

    assert [d.uuid for d in await t.listed("Inbox")] == [u]


def _counting(fake):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return fake.handler(request)

    return seen, httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _transport(fake, store=None, client=None):
    client = client or httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return Client("device", "https://auth.test", "https://sync.test", client=client, cache=store)


async def test_unchanged_root_costs_one_request():
    fake = FakeCloud()
    seen, client = _counting(fake)
    t = _transport(fake, SQLiteStore(":memory:"), client)
    u = await t.upload_pdf(sample_pdf(), "Spec", "Outbox")
    await t.listed("Outbox")

    seen.clear()
    assert [d.uuid for d in await t.listed("Outbox")] == [u]
    assert seen == [("GET", "/sync/v4/root")]


async def test_restart_reads_indexes_from_the_store():
    fake, store = FakeCloud(), SQLiteStore(":memory:")
    first = _transport(fake, store)
    u = await first.upload_pdf(sample_pdf(), "Spec", "Outbox")

    # A new process (restart, or the other container) sharing the store.
    seen, client = _counting(fake)
    reads = []
    get_many = store.cache_get_many
    store.cache_get_many = lambda keys: reads.append(len(keys)) or get_many(keys)
    second = _transport(fake, store, client)
    assert [d.uuid for d in await second.listed("Outbox")] == [u]
    assert [p for m, p in seen if p.startswith("/sync/v3/files/")] == []
    # Root index, then the doc indexes in one batch, then their metadata in one batch.
    assert len(reads) == 3
    # Payloads are not cached: a download still goes to the cloud.
    assert await second.file(u, ".pdf")
    assert any(p.startswith("/sync/v3/files/") for m, p in seen)


async def test_changed_root_fetches_only_changed_entries():
    fake = FakeCloud()
    ours, tablet = _transport(fake, SQLiteStore(":memory:")), _transport(fake, SQLiteStore(":memory:"))
    for i in range(3):
        await ours.upload_pdf(sample_pdf(), f"Spec {i}", "Outbox")
    docs = await ours.listed("Outbox")

    # Another device moves one document into a new folder.
    await tablet.move(docs[0].uuid, "Archive")

    before = ours.blob_fetches
    assert len(await ours.listed("Outbox")) == 2
    # New root index + the moved doc's index and metadata + the new folder's index and metadata.
    assert ours.blob_fetches - before == 5


async def test_store_keeps_only_blobs_of_the_current_root():
    fake, store = FakeCloud(), SQLiteStore(":memory:")
    t = _transport(fake, store)
    await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    await t.move((await t.listed("Inbox"))[0].uuid, "Outbox")
    await t.listed("Outbox")

    root_hash, _, root = await t.get_root()
    live = {root_hash}
    for e in root.entries:
        live.add(e.hash)
        live |= {f.hash for f in Index.parse(fake.blobs[e.hash]).entries if f.id.endswith((".metadata", ".content"))}
    assert {r["key"] for r in store._fetch("SELECT key FROM cache")} == {"cloud.blob:" + h for h in live}


async def test_cache_failure_falls_back_to_the_cloud():
    class Broken:
        def __getattr__(self, name):
            def fail(*a, **kw):
                raise RuntimeError("db down")
            return fail

    fake = FakeCloud()
    t = _transport(fake, Broken())
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    assert [d.uuid for d in await t.listed("Inbox")] == [u]


def test_notifications_url_derived_from_sync_host():
    t = Client("device", "https://auth.test", "https://sync.test/")
    assert t.notifications_url == "wss://sync.test/notifications/ws/json/1"
    assert t.notifications_enabled
    assert not Client("device", "https://a", "https://s", notifications_url="off").notifications_enabled
    assert default_notifications_url("http://localhost:3000") == "ws://localhost:3000/notifications/ws/json/1"


def test_parse_notification():
    raw = json.dumps({
        "message": {
            "attributes": {"event": "SyncComplete", "sourceDeviceID": "dev", "sourceDeviceDesc": "remarkable"},
            "messageId": "1",
            "publishTime": "2026-01-01T00:00:00Z",
        },
        "subscription": "sub",
    })
    assert parse_notification(raw)["event"] == "SyncComplete"
    assert parse_notification("not json") == {}
    assert parse_notification("[]") == {}


async def test_notifications_websocket_refreshes_token_on_401(cloud):
    fake, t = cloud
    seen = []

    def check_auth(connection, request):
        seen.append(request.headers["Authorization"])
        if request.headers["Authorization"] != "Bearer user-2":
            return connection.respond(HTTPStatus.UNAUTHORIZED, "expired\n")
        return None

    async def handler(ws):
        await ws.send(json.dumps({"message": {"attributes": {"event": "SyncComplete"}}}))
        await ws.send("{}")

    async with serve(handler, "127.0.0.1", 0, process_request=check_auth) as server:
        port = server.sockets[0].getsockname()[1]
        t.notifications_url = f"ws://127.0.0.1:{port}/notifications/ws/json/1"
        async with t.notifications() as events:
            got = [e async for e in events]

    assert seen == ["Bearer user-1", "Bearer user-2"]
    assert got == [{"event": "SyncComplete"}, {}]


async def test_folders_by_path(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Work/Notes")
    assert (await t.listed())[0].location == "/Work/Notes"
    notes = await t.ensure_folder("/Work/Notes/")
    assert await t.ensure_folder("Work/Notes") == notes and await t.ensure_folder("/") == ""
    assert await t.ensure_folder("Notes") != notes  # a folder of that name at the top level is another one
    await t.move(u, "/")
    assert (await t.listed())[0].location == "/"


async def test_edit_keeps_other_files_and_is_applied_again_after_a_conflict(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    before = {f.id: f.hash for f in (await t.entries())[1][u][1].entries}
    calls, written = [], []
    t.on_write = written.append

    async def change(index, meta):
        calls.append(meta["visibleName"])
        return {"visibleName": "New"}, {f"{u}/p1.rm": b"ink"}

    fake.conflict_next = True
    await t.edit(u, change)
    entry, index, meta = (await t.entries())[1][u]
    after = {f.id: f.hash for f in index.entries}
    assert calls == ["Spec", "Spec"] and meta["visibleName"] == "New"
    assert after[f"{u}.pdf"] == before[f"{u}.pdf"] and after[f"{u}/p1.rm"] == sha256(b"ink")
    assert entry.hash in written  # so the change feed can tell our writes from the user's

    async def escape(index, meta):
        return {}, {"other.pdf": b""}

    with pytest.raises(FileNotFoundError):
        await t.edit(u, escape)


def test_retry_after_header():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("Thu, 01 Jan 1970 00:00:00 GMT") == 0.0
    assert [parse_retry_after(v) for v in (None, "", "soon", "-3")] == [None] * 4


async def test_the_rate_limit_is_its_own_error_and_not_retried(cloud, caplog):
    fake, t = cloud
    t.retry_delays = (0, 0)
    fake.serve_root, fake.limit_headers = [False, False], {"Retry-After": "7", "X-Limit": "30"}
    with pytest.raises(RateLimited, match="try again in 7 s") as e:
        await t.entries()
    assert e.value.retry_after == 7 and fake.root_gets == 1
    [line] = [r for r in caplog.records if r.message == "cloud rate limit"]
    assert line.retry_after == "7" and line.headers["x-limit"] == "30"
    fake.limit_headers = {}
    with pytest.raises(RateLimited) as e:
        await t.entries()
    assert e.value.retry_after == RETRY_AFTER_S


async def test_what_a_commit_wrote_is_known_without_asking(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    asked = fake.root_gets
    root, entries = await t.entries(KNOWN)
    assert root == fake.root and u in entries and fake.root_gets == asked
    await t.entries()
    assert fake.root_gets == asked + 1


async def test_an_older_root_does_not_replace_a_newer_one(cloud):
    fake, t = cloud
    await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    new = t._known
    t._saw(Root("old", new.generation - 1, Index("4", []), new.at - 1))  # asked before the commit, answered after
    assert t._known is new
    reset = Root("reset", 1, Index("4", []), new.at + 1)  # asked after it: true, whatever its generation
    t._saw(reset)
    assert t._known is reset


async def test_a_failed_commit_leaves_the_known_root_alone(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    fake.conflict_next, fake.serve_root = True, [True, False]
    with pytest.raises(RateLimited):
        await t.trash(u)
    root, entries = await t.entries(KNOWN)
    assert root == fake.root and entries[u][2]["parent"] != "trash"


async def test_a_swap_whose_answer_was_lost_is_not_made_twice(cloud):
    fake, t = cloud
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    t.retry_delays = (0,)
    calls = 0

    async def change(index, meta):
        nonlocal calls
        calls += 1
        return {"visibleName": meta["visibleName"] + "+"}, {}

    fake.lose_swap_answer = True
    await t.edit(u, change)
    assert calls == 1 and [d.name for d in await t.listed()] == ["Spec+"]
    fake.conflict_next = True  # refused for real: applied again, on the new root
    await t.edit(u, change)
    assert calls == 3 and [d.name for d in await t.listed()] == ["Spec++"]


# --- the remembered root ----------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """The transport's clock, moved by hand and by its sleeps."""
    clock = SimpleNamespace(now=1000.0, slept=[], time=time.time)
    clock.monotonic = lambda: clock.now
    sleep = asyncio.sleep

    async def advance(s):
        clock.slept.append(s)
        clock.now += s
        await sleep(0)

    monkeypatch.setattr(cloud_module, "time", clock)
    monkeypatch.setattr(cloud_module.asyncio, "sleep", advance)
    return clock


@pytest.fixture
def remembering(cloud, clock):
    """The client as deployed: it remembers the root, and waits for the cloud."""
    fake, t = cloud
    t.root_max_age, t.root_wait_s = cloud_module.ROOT_MAX_AGE_S, cloud_module.ROOT_WAIT_S
    return fake, t


async def test_reading_for_a_minute_costs_six_root_requests(remembering, clock):
    fake, t = remembering
    for _ in range(240):  # four a second
        await t.entries()
        clock.now += 0.25
    assert fake.root_gets <= 6


async def test_simultaneous_callers_share_a_request(cloud):
    fake, t = cloud  # asks every time
    inner = fake.handler

    async def slow(request):
        await asyncio.sleep(0.01)
        return inner(request)

    t.client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    roots = await asyncio.gather(*(t.root(0) for _ in range(20)))
    assert fake.root_gets == 2  # those who came during the first share the second
    fake.serve_root = [False] * 5
    refused = await asyncio.gather(*(t.root(0) for _ in range(20)), return_exceptions=True)
    assert all(isinstance(r, RateLimited) for r in refused) and fake.root_gets == 3  # so is a refusal
    assert {r.hash for r in roots} == {fake.root}


async def test_the_change_feed_outdates_a_remembered_root(remembering, clock):
    fake, t = remembering
    first = await t.root()
    asked = clock.now
    clock.now += 1
    t.recorded(first.hash)  # the feed caught up with it
    assert await t.root() is first
    t.recorded("newer")
    t._saw(Root(first.hash, first.generation, first.index, asked))  # a request from before that, answered now
    clock.now += 1
    assert (await t.root()).at == clock.now and fake.root_gets == 2
    await t.root()
    assert fake.root_gets == 2


async def test_reading_falls_back_on_an_older_root(remembering, clock):
    fake, t = remembering
    first = await t.root()
    clock.now += 60
    fake.serve_root = [False]
    with staleness.watch():
        assert await t.root() is first and staleness.as_of()
        clock.now += 1
        assert await t.root() is first and fake.root_gets == 2  # not asked again so soon
    with pytest.raises(RateLimited):  # who names an age gets it, or nothing
        fake.serve_root = [False] * 9
        await t.root(10)
    fake.serve_root = [False] * 9
    clock.now += cloud_module.STALE_MAX_S
    with pytest.raises(RateLimited):
        await t.root()
    fake.serve_root = []
    with staleness.watch():
        assert (await t.root()).at == clock.now and staleness.as_of() is None


async def test_a_write_waits_for_the_cloud(remembering, clock):
    fake, t = remembering
    u = await t.upload_pdf(sample_pdf(), "Spec", "Inbox")
    fake.serve_root = [False, False]
    await t.trash(u)
    assert clock.slept == [RETRY_AFTER_S] * 2 and (await t.entries())[1][u][2]["parent"] == "trash"
    clock.slept.clear()
    fake.serve_root = [False] * 9
    with pytest.raises(RateLimited):
        await t.trash(u)
    assert sum(clock.slept) <= cloud_module.ROOT_WAIT_S
    clock.slept.clear()
    fake.serve_root, fake.limit_headers = [False], {"Retry-After": "60"}
    with pytest.raises(RateLimited):  # longer than a caller is kept waiting: says so at once
        await t.trash(u)
    assert clock.slept == []


async def test_a_folder_made_meanwhile_is_not_made_twice(remembering, clock):
    fake, t = remembering
    await t.entries()
    clock.now += 1
    made = await Client("device", "https://auth.test", "https://sync.test", client=t.client).ensure_folder("Work")
    assert await t.ensure_folder("Work") == made
    asked = fake.root_gets
    assert await t.ensure_folder("Work") == made and fake.root_gets == asked
