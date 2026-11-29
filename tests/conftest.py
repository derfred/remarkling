import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


def empty_postgres(url: str):
    """A store on the throwaway database TEST_DATABASE_URL, emptied."""
    import psycopg

    from inkbridge.core.store import PostgresStore

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return PostgresStore(url)


@pytest.fixture
def cloud_fake():
    from fakes import FakeCloud

    return FakeCloud()


@pytest.fixture
def tablet(cloud_fake):
    from fakes import Tablet

    return Tablet(cloud_fake)


@pytest.fixture
def bridge(cloud_fake, tmp_path, monkeypatch):
    """The bridge every entry point uses, on a fake cloud."""
    from fakes import transport
    from inkbridge import config
    from inkbridge.core import pipeline
    from inkbridge.core.store import SQLiteStore

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PUBLIC_URL", "https://ink.test")
    config.get_settings.cache_clear()
    if url := os.environ.get("TEST_DATABASE_URL"):
        store = empty_postgres(url)
    else:
        store = SQLiteStore(":memory:")
    b = pipeline.InkBridge(config.get_settings(), store, transport(cloud_fake, store))
    monkeypatch.setattr(pipeline, "_bridge", b)
    yield b
    store.close()
    config.get_settings.cache_clear()


@pytest.fixture
async def client(bridge):
    """The HTTP app, called in this test's event loop."""
    import httpx

    from inkbridge.api import create_app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://testserver") as c:
        c.bridge = bridge
        yield c
