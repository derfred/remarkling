import os
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).parent))


SCHEMA = "inkbridge_test"


def empty_postgres(url: str) -> str:
    """The URL of an empty database on the server at TEST_DATABASE_URL: tests use only the schema
    SCHEMA in it, and drop that."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
    return url + ("&" if "?" in url else "?") + "options=" + quote(f"-csearch_path={SCHEMA}")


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
    from inkbridge import bridge as bridge_module
    from inkbridge.store import PostgresStore, SQLiteStore

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PUBLIC_URL", "https://ink.test")
    config.get_settings.cache_clear()
    if url := os.environ.get("TEST_DATABASE_URL"):
        store = PostgresStore(empty_postgres(url))
    else:
        store = SQLiteStore(":memory:")
    b = bridge_module.InkBridge(config.get_settings(), store, transport(cloud_fake, store))
    monkeypatch.setattr(bridge_module, "_bridge", b)
    yield b
    store.close()
    config.get_settings.cache_clear()


@pytest.fixture
async def client(bridge):
    """The HTTP app, called in this test's event loop."""
    import httpx

    from inkbridge.server.app import create_app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://testserver") as c:
        c.bridge = bridge
        yield c
