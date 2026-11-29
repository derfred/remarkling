import threading
import time

import pytest

from inkbridge.push import uploads
from inkbridge.push.sources import Options
from inkbridge.store import SQLiteStore
from inkbridge.push.uploads import UploadError, Uploads, token_hash


@pytest.fixture
def grants(tmp_path):
    return Uploads(SQLiteStore(tmp_path / "s.db"))


def test_grant_round_trip_single_use_and_release(grants):
    token, grant = grants.create("Spec", "markdown", Options(ready_selector="#ready"))
    claimed = grants.claim(token)
    assert claimed == grant
    assert (claimed.title, claimed.kind, claimed.options) == ("Spec", "markdown", Options(ready_selector="#ready"))
    with pytest.raises(UploadError) as e:
        grants.claim(token)
    assert e.value.status == 409 and "still being pushed" in str(e.value)
    grants.release(claimed)  # a failed upload frees it again
    assert grants.claim(token) == grant
    grants.complete(grant, "rm-aaaaaa", {"doc_id": "rm-aaaaaa", "title": "Spec", "tablet_paths": []})
    grants.release(grant)  # no effect once it pushed something
    again = grants.claim(token)  # done: the result comes back instead of a new claim
    assert again.result == {"doc_id": "rm-aaaaaa", "title": "Spec", "tablet_paths": []}


def test_a_claim_that_never_finished_goes_stale(grants, monkeypatch):
    token, _ = grants.create("Spec")
    grants.claim(token)
    later = time.time() + uploads.CLAIM_STALE_S + 1
    monkeypatch.setattr(uploads.time, "time", lambda: later)
    assert grants.claim(token).result is None  # claimed afresh


def test_the_result_outlives_the_expiry(grants, monkeypatch):
    grants.ttl_s = 60
    token, grant = grants.create("Spec")
    grants.claim(token)
    grants.complete(grant, "rm-aaaaaa", {"doc_id": "rm-aaaaaa"})
    later = time.time() + 61
    monkeypatch.setattr(uploads.time, "time", lambda: later)
    assert grants.claim(token).result == {"doc_id": "rm-aaaaaa"}


def test_title_is_optional_and_options_need_a_kind_they_apply_to(grants):
    token, _ = grants.create(None, "rmdoc")
    claimed = grants.claim(token)
    assert claimed.title == "" and claimed.options == Options()
    for kind in ("pdf", "rmdoc"):
        with pytest.raises(ValueError, match="ready_selector does not apply"):
            grants.create("x", kind, Options(ready_selector="#ready"))
    for kind in ("markdown", "html", "rmdoc"):
        with pytest.raises(ValueError, match="layout does not apply"):
            grants.create("x", kind, Options(layout="tall"))
    grants.create("x", "html", Options(ready_selector="#ready"))
    token, _ = grants.create("x", "pdf", Options(layout="tall"))
    assert grants.claim(token).options.layout == "tall"


def test_grants_from_before_options_keep_their_ready_selector(grants):
    grants.store._execute(
        "INSERT INTO uploads (token_hash, title, kind, ready_selector, created_at, expires_at) "
        "VALUES (?, 'Old', 'html', '#ready', ?, ?)", (token_hash("old"), time.time(), time.time() + 60))
    assert grants.claim("old").options == Options(ready_selector="#ready")


def test_only_the_token_hash_is_stored(grants):
    token, _ = grants.create("Spec")
    [row] = grants.store._fetch("SELECT * FROM uploads")
    assert row["token_hash"] == token_hash(token) and token not in str(row)


def test_survives_a_restart(tmp_path):
    token, _ = Uploads(SQLiteStore(tmp_path / "s.db")).create("Spec")
    after_restart = Uploads(SQLiteStore(tmp_path / "s.db"))
    assert after_restart.claim(token).title == "Spec"
    with pytest.raises(UploadError):
        Uploads(SQLiteStore(tmp_path / "s.db")).claim(token)


def test_concurrent_claims_admit_one(tmp_path):
    token, _ = Uploads(SQLiteStore(tmp_path / "s.db")).create("Spec")
    results = []

    def claim():
        try:
            Uploads(SQLiteStore(tmp_path / "s.db")).claim(token)
            results.append("ok")
        except UploadError:
            results.append("refused")

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["ok"] + ["refused"] * 7


def test_unknown_and_expired_tokens_are_refused(grants, monkeypatch):
    with pytest.raises(UploadError) as e:
        grants.claim("nonsense")
    assert e.value.status == 403
    grants.ttl_s = 60
    token, _ = grants.create("Spec")
    later = time.time() + 61
    monkeypatch.setattr(uploads.time, "time", lambda: later)
    with pytest.raises(UploadError) as e:
        grants.claim(token)
    assert e.value.status == 410 and "expired" in str(e.value)


def test_old_grants_are_pruned(grants, monkeypatch):
    grants.create("Old")
    later = time.time() + grants.ttl_s + uploads.KEEP_S + 1
    monkeypatch.setattr(uploads.time, "time", lambda: later)
    grants.create("New")
    assert [r["title"] for r in grants.store._fetch("SELECT title FROM uploads")] == ["New"]


def test_unknown_kind_is_refused(grants):
    with pytest.raises(ValueError):
        grants.create("x", "docx")


def test_default_kind_is_pdf(grants):
    token, _ = grants.create("Spec")
    assert grants.claim(token).kind == "pdf"
