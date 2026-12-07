"""The default HTTP recognizer (TRANSCRIBER_URL): the wire contract with an external service —
a synchronous answer, a poll URL, an await URL — against a fake service (httpx.MockTransport)."""

import json

import httpx
import pytest

import inkbridge.reading.http_recognizer as http_recognizer
from inkbridge.reading.http_recognizer import HttpRecognizer, RecognizerError
from inkbridge.reading.recognizer import PROTOCOL, PageJob, Reading, job_to_dict, readings_from_json

BASE = "https://ml.test:8080"


def job(image=b"\x89PNG-fake", **kw):
    args = dict(rm_uuid="u1", page_id="p1", page=1, ink="ink-1", since_ink=None,
                width=100.0, height=200.0, unit_scale=0.5, unit_origin=(1.0, 2.0),
                strokes=[], print_text="", typed="", highlights=[], image=image, meta={"name": "Doc"})
    args.update(kw)
    return PageJob(**args)


def service(handler, **kw):
    """An HttpRecognizer whose HTTP goes to `handler`; the requests it made are in `service.requests`."""
    requests = []

    def wrap(request):
        requests.append(request)
        return handler(request)

    rec = HttpRecognizer(BASE, token="sekret", client=httpx.AsyncClient(transport=httpx.MockTransport(wrap)), **kw)
    rec.requests = requests
    return rec


def readings(text="hello", kind="text", data=None):
    return httpx.Response(200, json={"readings": [{"kind": kind, "text": text, **({"data": data} if data is not None else {})}]})


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(http_recognizer, "POLL_START_S", 0.01)
    monkeypatch.setattr(http_recognizer, "POLL_MAX_S", 0.02)


# --- the wire helpers ---------------------------------------------------------------


def test_job_to_dict_is_the_job_without_the_image_plus_the_protocol():
    d = job_to_dict(job(image=b"png"))
    assert "image" not in d and d["protocol"] == PROTOCOL
    assert d["rm_uuid"] == "u1" and d["ink"] == "ink-1" and d["unit_origin"] == (1.0, 2.0)
    assert json.loads(json.dumps(d))["unit_origin"] == [1.0, 2.0]  # JSON-safe as sent (tuples go as arrays)


def test_readings_from_json():
    assert readings_from_json({"readings": [{"kind": "text", "text": "hi", "data": {"n": 1}}]}) == \
           [Reading(kind="text", text="hi", data={"n": 1})]
    assert readings_from_json({"readings": [{"kind": "text"}]}) == [Reading(kind="text", text="")]
    for bad in ({}, {"readings": "x"}, {"readings": [{"text": "x"}]}, {"readings": [{"kind": 1, "text": ""}]}, []):
        with pytest.raises(ValueError):
            readings_from_json(bad)


# --- synchronous ---------------------------------------------------------------------


async def test_a_synchronous_answer_is_posted_as_multipart_and_read():
    def handler(request):
        assert request.method == "POST" and request.url.path == "/read"
        assert request.headers["Authorization"] == "Bearer sekret"
        assert request.headers["content-type"].startswith("multipart/form-data")
        body = request.content
        assert json.dumps(job_to_dict(job())).encode() in body  # the "job" part, application/json
        assert b'Content-Type: application/json' in body and b'name="job"' in body
        assert b'name="image"; filename="page.png"' in body and b"\x89PNG-fake" in body
        return readings("page one", data={"strokes": 3})

    rec = service(handler)
    got = await rec.read(job())
    assert got == [Reading(kind="text", text="page one", data={"strokes": 3})]
    assert len(rec.requests) == 1


async def test_no_image_part_when_the_page_cannot_be_rendered():
    def handler(request):
        assert b'name="image"' not in request.content
        return readings()

    rec = service(handler)
    await rec.read(job(image=None))


async def test_no_bearer_without_a_token():
    def handler(request):
        assert "Authorization" not in request.headers
        return readings()

    rec = service(handler)
    rec.token = ""
    await rec.read(job())


# --- poll ------------------------------------------------------------------------------


async def test_a_poll_url_is_followed_until_the_readings_arrive():
    state = {"n": 0}

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"status": "pending", "poll": "/reads/abc"})
        assert request.url.path == "/reads/abc"
        assert request.headers["Authorization"] == "Bearer sekret"  # same origin: the token goes along
        state["n"] += 1
        return httpx.Response(202, json={"status": "pending"}) if state["n"] < 3 else readings("done")

    rec = service(handler)
    assert await rec.read(job()) == [Reading(kind="text", text="done")]
    assert [r.method for r in rec.requests] == ["POST", "GET", "GET", "GET"]


async def test_a_bare_location_header_means_poll():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, headers={"Location": f"{BASE}/reads/xyz"})
        assert request.method == "GET" and request.url.path == "/reads/xyz"
        return readings()

    rec = service(handler)
    assert await rec.read(job()) == [Reading(kind="text", text="hello")]


async def test_a_poll_may_switch_to_await_and_back():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"poll": "/r/1"})
        if request.url.path == "/r/1":
            return httpx.Response(202, json={"await": "/r/1/wait"})
        assert request.url.path == "/r/1/wait"
        return readings("switched")

    rec = service(handler)
    assert await rec.read(job()) == [Reading(kind="text", text="switched")]
    assert [r.url.path for r in rec.requests] == ["/read", "/r/1", "/r/1/wait"]


# --- await -----------------------------------------------------------------------------


async def test_an_await_url_is_one_held_get_reissued_when_the_hold_drops():
    state = {"n": 0}

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"status": "pending", "await": "/reads/abc/wait"})
        assert request.method == "GET" and request.url.path == "/reads/abc/wait"
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ReadTimeout("the hold dropped", request=request)
        return readings("ready")

    rec = service(handler)
    assert await rec.read(job()) == [Reading(kind="text", text="ready")]
    assert [r.method for r in rec.requests] == ["POST", "GET", "GET"]  # the await was re-issued


# --- failures --------------------------------------------------------------------------


async def test_an_error_status_raises_with_status_and_snippet():
    def handler(request):
        return httpx.Response(500, text="model exploded")

    rec = service(handler)
    with pytest.raises(RecognizerError, match="500.*model exploded"):
        await rec.read(job())


async def test_a_gone_read_raises():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"poll": "/r/1"})
        return httpx.Response(410, text="forgotten")

    rec = service(handler)
    with pytest.raises(RecognizerError, match="no longer has this read: 410"):
        await rec.read(job())


async def test_a_202_without_a_url_is_a_protocol_error():
    def handler(request):
        return httpx.Response(202, json={"status": "pending"})

    rec = service(handler)
    with pytest.raises(RecognizerError, match="without a poll/await URL"):
        await rec.read(job())


async def test_an_off_origin_redirect_is_refused_and_never_requested():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"poll": "https://evil.test/steal"})
        raise AssertionError("must not be called")

    rec = service(handler)
    with pytest.raises(RecognizerError, match="off its origin"):
        await rec.read(job())
    assert len(rec.requests) == 1  # the token was not sent anywhere


async def test_a_transport_error_raises():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    rec = service(handler)
    with pytest.raises(RecognizerError, match="connection refused"):
        await rec.read(job())


async def test_a_malformed_200_raises():
    def handler(request):
        return httpx.Response(200, json={"nope": True})

    rec = service(handler)
    with pytest.raises(RecognizerError, match="bad answer"):
        await rec.read(job())


async def test_the_timeout_is_the_total_budget_of_one_read():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"poll": "/r/1"})
        return httpx.Response(202, json={"status": "pending"})

    rec = service(handler, timeout_s=0.1)
    with pytest.raises(RecognizerError, match="timed out"):
        await rec.read(job())
    assert len(rec.requests) > 2  # it kept polling until the budget ran out


async def test_a_redirect_loop_fails_instead_of_hanging():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"poll": "/r/1"})
        return httpx.Response(202, json={"poll": "/r/1"})

    rec = service(handler)
    with pytest.raises(RecognizerError, match="more than"):
        await rec.read(job())
    assert len(rec.requests) == 1 + http_recognizer.HOP_LIMIT  # POST + one GET per hop, then it gives up


# --- construction and the bridge --------------------------------------------------------


def test_needs_a_url_and_kinds():
    with pytest.raises(ValueError):
        HttpRecognizer("")
    with pytest.raises(ValueError):
        HttpRecognizer(BASE, kinds=())
    rec = HttpRecognizer(BASE + "/", name="ml", kinds=("text", "lines"), timeout_s=60)
    assert rec.url == BASE and rec.name == "ml" and rec.kinds == ("text", "lines") and rec.timeout_s == 60


def test_the_bridge_uses_the_http_recognizer_from_transcriber_url(bridge, cloud_fake, monkeypatch):
    from fakes import transport
    from inkbridge.bridge import InkBridge
    from inkbridge.config import Settings
    from inkbridge.reading.transcribe import Transcriber

    monkeypatch.delenv("TRANSCRIBER", raising=False)
    monkeypatch.setenv("TRANSCRIBER_URL", "https://ml.test:8080/")
    monkeypatch.setenv("TRANSCRIBER_TOKEN", "sekret")
    monkeypatch.setenv("TRANSCRIBER_TIMEOUT_S", "60")
    monkeypatch.setenv("TRANSCRIBER_KINDS", "text, lines")
    b = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    t = b.transcriber
    assert isinstance(t, Transcriber)
    r = t.recognizer
    assert isinstance(r, HttpRecognizer)
    assert (r.url, r.token, r.timeout_s, r.name, r.kinds) == \
           ("https://ml.test:8080", "sekret", 60.0, "http", ("text", "lines"))

    monkeypatch.setenv("TRANSCRIBER_URL", "")  # defaults
    monkeypatch.delenv("TRANSCRIBER_TOKEN", raising=False)
    monkeypatch.delenv("TRANSCRIBER_TIMEOUT_S", raising=False)
    monkeypatch.delenv("TRANSCRIBER_KINDS", raising=False)
    b = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    assert b.transcriber is None  # no recognizer configured

    monkeypatch.setenv("TRANSCRIBER_URL", "https://ml.test:8080")
    b = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    assert b.transcriber.recognizer.kinds == ("text",) and b.transcriber.recognizer.name == "http"

    monkeypatch.setenv("TRANSCRIBER", "fake_addon:recognizer")  # both set: off, not fatal
    b = InkBridge(Settings(database_url="sqlite:///:memory:"), bridge.store, transport(cloud_fake, bridge.store))
    assert b.transcriber is None


async def test_end_to_end_a_page_is_transcribed_through_the_service(bridge, tablet):
    from inkbridge.reading.transcribe import Transcriber
    from rmfixtures import line, notebook, rm_page

    def handler(request):
        if request.method == "POST":
            assert b'"protocol": 1' in request.content  # the job part carries the protocol version
            assert b"\x89PNG" in request.content  # the rendered page
            return httpx.Response(202, json={"status": "pending", "poll": "/reads/1"})
        return readings("one line", data={"n": 1})

    rec = service(handler, name="ml")
    transcriber = Transcriber(bridge.library, bridge.reader, bridge.store, rec)
    u = await tablet.upload(notebook([rm_page([line([(0, 0), (10, 0)])])]), "Notes")
    await bridge.feed.observe()
    while await bridge.strokes.step():
        pass
    assert transcriber.pending() != []
    assert await transcriber.step() is True
    assert await transcriber.step() is False
    assert [r.method for r in rec.requests] == ["POST", "GET"]
    rows = bridge.store.transcripts(u)
    assert [(r["kind"], r["text"], r["author"], r["data"]) for r in rows] == [("text", "one line", "ml", {"n": 1})]
    node = await bridge.library.get(u)
    assert all(r["ink"] == node.ink[r["page_id"]] for r in rows)  # keyed by the page's current ink
