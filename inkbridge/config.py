"""Settings read from the environment (a Kubernetes Secret / ConfigMap in production)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class Settings:
    # reMarkable
    rm_device_token: str = field(default_factory=lambda: _env("RM_DEVICE_TOKEN"))
    rm_auth_host: str = field(
        default_factory=lambda: _env("RM_AUTH_HOST", "https://webapp-prod.cloud.remarkable.engineering")
    )
    rm_sync_host: str = field(default_factory=lambda: _env("RM_SYNC_HOST", "https://internal.cloud.remarkable.com"))
    # Width of a blank page in .rm units: 1404 on reMarkable 2, 1620 on the Paper Pro. Ink on PDF
    # pages does not depend on it (renderer.PDF_PT_PER_UNIT).
    rm_page_width_units: float = field(default_factory=lambda: float(_env("RM_PAGE_WIDTH_UNITS", "1404")))
    inbox_folder: str = field(default_factory=lambda: _env("RM_INBOX", "Inbox"))

    # Service
    # The base URL create_upload's links start with. Empty: the one the MCP request came in on
    # (X-Forwarded-Proto/-Host/-Prefix, else Host), which the caller can evidently reach.
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL").rstrip("/"))
    # Lifetime of an upload URL, and the largest upload it takes (the proxy in front has its own limit).
    upload_ttl_s: int = field(default_factory=lambda: int(_env("UPLOAD_TTL_S", "900")))
    upload_max_mb: int = field(default_factory=lambda: int(_env("UPLOAD_MAX_MB", "50")))
    # Host names /mcp answers to (DNS rebinding protection), comma-separated. Empty: any host.
    mcp_allowed_hosts: list[str] = field(
        default_factory=lambda: [h for h in _env("MCP_ALLOWED_HOSTS").split(",") if h]
    )
    # The poller wakes on the cloud's notifications websocket (one message per sync). Empty derives
    # wss://<sync host>/notifications/ws/json/1; "off" disables it and the poller just polls.
    rm_notifications_url: str = field(default_factory=lambda: _env("RM_NOTIFICATIONS_URL"))
    # Poll interval while there is no websocket ("off", or disconnected). An idle poll
    # is one GET of the root pointer (listings and index blobs are cached), so poll often.
    poll_interval_s: int = field(default_factory=lambda: int(_env("POLL_INTERVAL_S", "60")))
    # Safety-net poll while the websocket is up, in case a notification is lost.
    poll_fallback_s: int = field(default_factory=lambda: int(_env("POLL_FALLBACK_S", "900")))
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "./data")))
    # Document store: postgres://user:pass@host/db, sqlite:///relative.db or sqlite:////abs/path.db.
    # Empty means SQLite at DATA_DIR/inkbridge.sqlite3. See store.open_store().
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))
    # How long events and ink versions are kept: how far back a change cursor or a `since` can reach.
    retention_days: int = field(default_factory=lambda: int(_env("RETENTION_DAYS", "90")))
    # The poller indexes the text of the whole library ("off" stops it); larger PDFs are left out.
    text_index: bool = field(default_factory=lambda: _env("TEXT_INDEX", "on").lower() not in ("off", "0", "false", "no"))
    text_index_max_mb: float = field(default_factory=lambda: float(_env("TEXT_INDEX_MAX_MB", "80")))
    # A recognizer addon that transcribes ink in the poller: "module:attr" naming a
    # reading.recognizer.Recognizer in a package the deployment installs. Empty: none, and no
    # transcripts are produced (agents' own, via the API, still are).
    transcriber: str = field(default_factory=lambda: _env("TRANSCRIBER"))
    # The default recognizer instead: an external HTTP service (reading/http_recognizer.py has the
    # wire contract). Mutually exclusive with TRANSCRIBER; both set: logged error, transcription off.
    transcriber_url: str = field(default_factory=lambda: _env("TRANSCRIBER_URL").rstrip("/"))
    # Its Bearer token (sent only to its own origin), the total time one page's read may take — the
    # POST plus any polling/awaiting of a pending answer — the transcripts' author, and the
    # comma-separated kinds it writes (default "text").
    transcriber_token: str = field(default_factory=lambda: _env("TRANSCRIBER_TOKEN"))
    transcriber_timeout_s: float = field(default_factory=lambda: float(_env("TRANSCRIBER_TIMEOUT_S", "300")))
    transcriber_name: str = field(default_factory=lambda: _env("TRANSCRIBER_NAME", "http"))
    transcriber_kinds: tuple[str, ...] = field(
        default_factory=lambda: tuple(k.strip() for k in _env("TRANSCRIBER_KINDS", "text").split(",") if k.strip())
    )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "inkbridge.sqlite3"


@lru_cache
def get_settings() -> Settings:
    return Settings()
