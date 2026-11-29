import os
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).parent))

SCHEMA = "inkbridge_test"


@pytest.fixture(scope="session")
def database() -> str:
    """The server tests run on: a Postgres that TEST_DATABASE_URL names. They use only the schema
    SCHEMA in it, and drop that."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.exit("TEST_DATABASE_URL is not set: the tests need a Postgres (see README, Local setup)", 2)
    return url


@pytest.fixture
def db_url(database) -> str:
    """The URL of an empty database."""
    import psycopg

    with psycopg.connect(database, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.execute(f"CREATE SCHEMA {SCHEMA}")
    return database + ("&" if "?" in database else "?") + "options=" + quote(f"-csearch_path={SCHEMA}")


@pytest.fixture
def store(db_url):
    from inkbridge.core.store import Store

    s = Store(db_url)
    yield s
    s.close()


@pytest.fixture
def cloud_fake():
    from fakes import FakeCloud

    return FakeCloud()


@pytest.fixture
def tablet(cloud_fake):
    from fakes import Tablet

    return Tablet(cloud_fake)


@pytest.fixture
def bridge(cloud_fake, store, monkeypatch):
    """The bridge every entry point uses, on a fake cloud."""
    from fakes import transport
    from inkbridge import config
    from inkbridge.core import pipeline

    monkeypatch.setenv("PUBLIC_URL", "https://ink.test")
    config.get_settings.cache_clear()
    b = pipeline.InkBridge(config.get_settings(), store, transport(cloud_fake, store))
    monkeypatch.setattr(pipeline, "_bridge", b)
    yield b
    config.get_settings.cache_clear()


@pytest.fixture
async def client(bridge):
    """The HTTP app, called in this test's event loop."""
    import httpx

    from inkbridge.api import create_app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app()), base_url="http://testserver") as c:
        c.bridge = bridge
        yield c
