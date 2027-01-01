"""
One test per bug that reached the dashboard.

WHY fakes only at the edges (the HuggingFace pipeline and the Bluesky client):
everything between them is the real code path, including a real SQLite file.
The original bugs were in how the layers fit together, so mocking our own
functions would have hidden them.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import database, ingestion, main
from app.model import ToxicityClassifier


def fake_pipeline(texts, top_k=1, **kwargs):
    """Mimics the real output: every class with top_k=None, else only the winner."""
    results = []
    for text in texts:
        toxic = 0.9 if "hate" in text else 0.05
        scores = [{"label": "LABEL_0", "score": 1 - toxic}, {"label": "LABEL_1", "score": toxic}]
        scores.sort(key=lambda c: c["score"], reverse=True)
        results.append(scores if top_k is None else scores[0])
    return results


@pytest.fixture()
def classifier(monkeypatch) -> ToxicityClassifier:
    monkeypatch.setattr(ToxicityClassifier, "_instance", None)
    instance = ToxicityClassifier()
    instance._pipeline = fake_pipeline
    monkeypatch.setattr(main, "classifier", instance)
    return instance


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(database, "_db_initialized", False)
    return database


@pytest.fixture()
def bluesky(monkeypatch) -> dict[str, list[str]]:
    """Maps each search term to the post texts Bluesky returns for it."""
    posts: dict[str, list[str]] = {}

    def search_posts(params):
        records = [
            SimpleNamespace(record=SimpleNamespace(text=t, created_at="2026-03-01T12:00:00+02:00"))
            for t in posts.get(params["q"], [])
        ]
        return SimpleNamespace(posts=records)

    feed = SimpleNamespace(search_posts=search_posts)
    client = SimpleNamespace(app=SimpleNamespace(bsky=SimpleNamespace(feed=feed)))
    monkeypatch.setattr(ingestion, "get_client", lambda: client)
    return posts


# No `with` block, so the startup thread (model download) does not run.
api = TestClient(main.app)


def test_confident_benign_post_gets_a_low_score(classifier):
    result = classifier.predict("I love my garden today")
    assert result["label"] == "non-toxic"
    assert result["score"] == pytest.approx(0.05)


def test_label_named_non_toxic_is_not_read_as_toxic(classifier):
    classifier._pipeline = lambda texts, **kw: [
        [{"label": "non-toxic", "score": 0.8}, {"label": "toxic", "score": 0.2}] for _ in texts
    ]
    assert classifier.predict("hello there")["score"] == pytest.approx(0.2)


def test_empty_database_is_seeded(classifier, db, bluesky):
    bluesky["unalive"] = ["please do not say unalive in this house"]
    db.seed_if_empty()
    assert db.get_post_count() == 1


def test_fetching_the_same_post_twice_stores_it_once(classifier, db, bluesky):
    bluesky["sus"] = ["that whole story sounds sus to me"]
    first = api.post("/fetch-and-analyze", json={"queries": ["sus"]}).json()["posts"]
    second = api.post("/fetch-and-analyze", json={"queries": ["sus"]}).json()["posts"]
    stored = api.get("/posts").json()
    assert stored["total"] == 1
    assert first == second == stored["posts"]


def test_post_keeps_its_own_time_and_search_term(classifier, db, bluesky):
    # The text does not contain the term, as when Bluesky matches a link.
    bluesky["seggs"] = ["a completely different sentence here"]
    body = {"queries": ["unalive", "seggs"]}
    post = api.post("/fetch-and-analyze", json=body).json()["posts"][0]
    assert post["query_term"] == "seggs"
    assert post["created_at"] == "2026-03-01T10:00:00Z"


def test_old_rows_without_timezone_are_returned_as_utc(db):
    db.save_post("an older row", "toxic", 0.9, "bluesky")
    with db._get_connection() as conn:
        conn.execute("UPDATE posts SET created_at = '2026-03-01 10:00:00'")
    assert db.get_recent_posts()[0]["created_at"] == "2026-03-01T10:00:00Z"


def test_fetch_before_model_is_loaded_says_so(classifier, db):
    classifier._pipeline = None
    response = api.post("/fetch-and-analyze", json={}).json()
    assert "not loaded" in response["message"]


def test_hung_bluesky_call_does_not_block_past_the_timeout(monkeypatch):
    monkeypatch.setattr(ingestion, "FETCH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(ingestion, "get_client", lambda: time.sleep(1))
    start = time.monotonic()
    assert ingestion.fetch_posts("unalive") == []
    assert time.monotonic() - start < 0.8


def test_graph_uses_the_requested_threshold_and_toxic_posts_only(db):
    for i in range(3):
        db.save_post(f"unalive garden {'x' * (i + 3)}", "non-toxic", 0.1, "bluesky")
        db.save_post(f"unalive hatred {'y' * (i + 3)}", "toxic", 0.8, "bluesky")

    def ratios(**params):
        nodes = api.get("/graph-data", params=params).json()["nodes"]
        return {n["id"]: n["toxic_ratio"] for n in nodes}

    assert ratios() == {"unalive": 0.5, "garden": 0.0, "hatred": 1.0}
    assert ratios(threshold=0.9) == {"unalive": 0.0, "garden": 0.0, "hatred": 0.0}
    assert ratios(toxic_only=True) == {"unalive": 1.0, "hatred": 1.0}
