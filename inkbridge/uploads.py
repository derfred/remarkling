"""Upload grants: short-lived URLs that take a file's bytes straight to push_document.

An agent with a shell asks for one over MCP (`create_upload`) and sends the file with
`curl -T file.pdf <url>`, so large files never pass through the model's context. The URL is the
credential: its token is a random secret, and the store keeps only the token's SHA-256 with the
grant (title, kind, push options, target, expiry). Claiming a grant is one conditional UPDATE, so a URL pushes once,
across the server and poller containers and across restarts, and expires after UPLOAD_TTL_S.

A grant is created, then claimed by an upload, then done (it holds the push's result) or, if the
push failed, released to be claimed again. Sending to a done URL again returns the same result
without pushing again: a client whose connection timed out while the push went through just
retries. A claim that never finished (a restart mid-push) goes stale after CLAIM_STALE_S.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .core.sources import CLASSES, KINDS, Options

if TYPE_CHECKING:
    from .core.store import Store

# Expired grants stay this long, as a record of what was uploaded, then are deleted.
KEEP_S = 7 * 86400
# A claim older than this with no result is taken to have died with its process.
CLAIM_STALE_S = 600


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Grant:
    title: str  # "" for none: the title then comes from the content
    kind: str  # pdf | html | markdown | rmdoc, declared by create_upload
    options: Options
    expires: float
    token_hash: str
    target: dict[str, Any] = field(default_factory=dict)  # pipeline.Target's fields
    result: dict[str, Any] | None = None  # set once done: what the upload returned


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Uploads:
    def __init__(self, store: Store, ttl_s: float = 900):
        self.store = store
        self.ttl_s = ttl_s

    def create(self, title: str | None, kind: str = "pdf", options: Options | None = None,
               target: dict[str, Any] | None = None) -> tuple[str, Grant]:
        """A grant for one file of `kind`, pushed with `options` to `target`. A ValueError (a PushError for
        options) if the options do not apply to the kind."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        options = options or Options()
        options.check(CLASSES[kind])
        title = (title or "").strip()
        token = secrets.token_urlsafe(24)
        t = time.time()
        grant = Grant(title, kind, options, t + self.ttl_s, token_hash(token), target or {})
        kept = json.loads(options.to_json() or "{}") | ({"target": target} if target else {})
        self.store.upload_prune(t - KEEP_S)
        self.store.upload_create(grant.token_hash, title, kind, json.dumps(kept) if kept else None, t, grant.expires)
        return token, grant

    def claim(self, token: str) -> Grant:
        """The grant behind a token, claimed for one upload. A done grant comes back with its
        `result` set and is not claimed. An UploadError if there is nothing to claim."""
        h = token_hash(token)
        t = time.time()
        claimed = self.store.upload_claim(h, t, t - CLAIM_STALE_S)
        row = self.store.upload_get(h)
        if row is None:
            raise UploadError(403, "invalid upload URL")
        # Grants made before options were kept hold only a ready_selector.
        options = (Options.from_json(row["options"]) if row.get("options")
                   else Options(ready_selector=row["ready_selector"]))
        grant = Grant(row["title"], row["kind"], options, row["expires_at"], h,
                      json.loads(row.get("options") or "{}").get("target") or {},
                      json.loads(row["result"]) if row.get("result") else None)
        if claimed or grant.result is not None:
            return grant
        if row["doc_id"] is not None:  # done before results were kept
            raise UploadError(410, f"upload URL already used, for {row['doc_id']}")
        if row["expires_at"] <= t:
            raise UploadError(410, "upload URL expired; ask for a new one with create_upload")
        raise UploadError(409, "an upload to this URL is still being pushed; retry in a minute")

    def release(self, grant: Grant) -> None:
        """Make a claimed grant usable again: the upload failed and pushed nothing."""
        self.store.upload_release(grant.token_hash)

    def complete(self, grant: Grant, doc_id: str, result: dict[str, Any]) -> None:
        self.store.upload_done(grant.token_hash, doc_id, result)
        grant.result = result


def get_uploads() -> Uploads:
    from .config import get_settings
    from .core.pipeline import get_bridge

    return Uploads(get_bridge().store, get_settings().upload_ttl_s)
