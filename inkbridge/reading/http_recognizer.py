"""The default recognizer: an external HTTP service reads pages (TRANSCRIBER_URL).

The wire contract (protocol 1) — one request per page, all on the service's own origin:

    POST {TRANSCRIBER_URL}/read
    Authorization: Bearer <TRANSCRIBER_TOKEN>          (only if set)
    Content-Type: multipart/form-data
      part "job":   application/json — job_to_dict(PageJob) (the image excluded, "protocol": 1)
      part "image": image/png        — PageJob.image, if the page can still be rendered

    200 OK   {"readings": [{"kind", "text", "data"?}]}  → done
    202      {"status": "pending", "poll": "<url>"}    → GET <url> every few seconds until 200
             {"status": "pending", "await": "<url>"}   → one GET <url>, held open until 200
             (a bare "Location" header on the 202 means poll at that URL)

A follow-up URL may be relative (resolved against TRANSCRIBER_URL); an absolute one must stay on
the service's origin, and the Bearer token is only ever sent there. A follow-up GET answers 200
with the readings (done), 202 (still working; the body may name a fresh poll/await URL), or
404/410 (the read is gone). Any other status, a transport error, a malformed body or the timeout
raises RecognizerError, and the transcriber backs the page off and tries again later — re-POSTing
is safe, the service can key its own cache on (page_id, ink).

TRANSCRIBER_TIMEOUT_S is the total budget of one read(): the POST plus all polling/awaiting. Poll
GETs get a short read timeout; the await GET is held open by the service and re-issued when the
hold drops, while budget remains.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .recognizer import PageJob, Reading, job_to_dict, readings_from_json

log = logging.getLogger(__name__)

CONNECT_S = 10.0   # connect (and pool/write floor) timeout of every request
POLL_READ_S = 30.0  # read timeout of one poll GET
AWAIT_READ_S = 120.0  # read timeout of one await GET (the service holds it open this long at most)
POLL_START_S = 1.0  # pause before the first poll GET, doubled after each pending one, up to ...
POLL_MAX_S = 10.0
HOP_LIMIT = 8  # poll/await URLs followed per read, so a redirect loop fails instead of hanging


class RecognizerError(Exception):
    """The service could not read the page. The transcriber logs it and backs the page off."""


def _origin(url: str) -> tuple[str, str, int | None]:
    s = urlsplit(url)
    return s.scheme.lower(), (s.hostname or "").lower(), s.port


class HttpRecognizer:
    """A Recognizer that calls an external service over HTTP (the contract in the module docstring).

    `kinds` come from config, not from the service: the transcriber needs them before the first
    call. The service is expected to answer with exactly those kinds; anything else is dropped by
    the transcriber. `client` is injectable for tests; one is created (and closed by aclose) else.
    """

    def __init__(self, url: str, token: str = "", name: str = "http", kinds: tuple[str, ...] = ("text",),
                 timeout_s: float = 300.0, client: httpx.AsyncClient | None = None):
        if not url:
            raise ValueError("an HTTP recognizer needs a URL")
        if not kinds:
            raise ValueError("an HTTP recognizer declares no kinds")
        self.url = url.rstrip("/")
        self.token = token
        self.name = name
        self.kinds = tuple(kinds)
        self.timeout_s = timeout_s
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def read(self, job: PageJob) -> list[Reading]:
        deadline = time.monotonic() + self.timeout_s
        r = await self._request("POST", f"{self.url}/read", deadline=deadline, files=self._payload(job))
        current: tuple[str, str] | None = None
        poll_s = POLL_START_S
        for hops in range(HOP_LIMIT + 1):
            if r.status_code == 200:
                try:
                    return readings_from_json(r.json())
                except (ValueError, TypeError) as e:
                    raise RecognizerError(f"bad answer from the recognizer service: {e}") from e
            if r.status_code == 202:
                if hops == HOP_LIMIT:
                    raise RecognizerError(f"the recognizer service redirected more than {HOP_LIMIT} times")
                current = self._follow(r, current)
                url, mode = current
                if mode == "poll":
                    await self._pause(poll_s, deadline)
                    poll_s = min(poll_s * 2, POLL_MAX_S)
                    r = await self._request("GET", url, deadline=deadline, read_s=POLL_READ_S)
                else:
                    r = await self._await(url, deadline)
                continue
            if r.status_code in (404, 410):
                raise RecognizerError(f"the recognizer service no longer has this read: {r.status_code}")
            raise RecognizerError(f"the recognizer service answered {r.status_code}: {r.text[:200]}")
        raise RecognizerError("unreachable")  # the loop always returns or raises

    def _payload(self, job: PageJob) -> dict[str, Any]:
        files: dict[str, Any] = {"job": (None, json.dumps(job_to_dict(job)), "application/json")}
        if job.image is not None:
            files["image"] = ("page.png", job.image, "image/png")
        return files

    def _follow(self, r: httpx.Response, current: tuple[str, str] | None) -> tuple[str, str]:
        """Where a 202 sends us next: (url, "poll"|"await"). The body's "await"/"poll" wins; a bare
        Location header means poll; no URL at all means keep going where we are (only a follow-up
        can). Off-origin URLs are refused, so the token is never sent elsewhere."""
        try:
            body = r.json() if r.content else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        ref, mode = body.get("await"), "await"
        if not ref:
            ref, mode = body.get("poll"), "poll"
        if not ref:
            ref, mode = r.headers.get("location"), "poll"
        if not isinstance(ref, str) or not ref:
            if current is not None:
                return current
            raise RecognizerError("the recognizer service answered 202 without a poll/await URL or a Location")
        url = urljoin(self.url + "/", ref)
        if _origin(url) != _origin(self.url):
            raise RecognizerError(f"the recognizer service redirected off its origin: {url}")
        return url, mode

    async def _await(self, url: str, deadline: float) -> httpx.Response:
        """One GET the service holds open until the read is ready. A dropped hold (a read timeout)
        is re-issued while budget remains — the GET is idempotent."""
        while True:
            if deadline - time.monotonic() <= 0:
                raise RecognizerError(f"timed out after {self.timeout_s:.0f}s awaiting {url}")
            try:
                return await self._request("GET", url, deadline=deadline, read_s=AWAIT_READ_S)
            except httpx.ReadTimeout:
                if deadline - time.monotonic() <= 0:
                    raise RecognizerError(f"timed out after {self.timeout_s:.0f}s awaiting {url}") from None
                log.info("the recognizer service dropped the await; re-issuing", extra={"url": url})

    async def _pause(self, s: float, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RecognizerError(f"timed out after {self.timeout_s:.0f}s waiting for the recognizer service")
        await asyncio.sleep(min(s, remaining))

    async def _request(self, method: str, url: str, *, deadline: float,
                       files: dict[str, Any] | None = None, read_s: float | None = None) -> httpx.Response:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RecognizerError(f"timed out after {self.timeout_s:.0f}s waiting for the recognizer service")
        read = remaining if read_s is None else min(read_s, remaining)
        headers = {}
        if self.token and _origin(url) == _origin(self.url):
            headers["Authorization"] = f"Bearer {self.token}"
        timeout = httpx.Timeout(connect=CONNECT_S, read=read, write=max(read, CONNECT_S), pool=CONNECT_S)
        try:
            return await self.client.request(method, url, headers=headers, files=files, timeout=timeout)
        except httpx.TimeoutException:
            raise  # _await catches a dropped hold itself; the budget check above covers the rest
        except httpx.TransportError as e:
            raise RecognizerError(f"{method} {url} failed: {e}") from e
