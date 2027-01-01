"""
SQLite database for storing post classification results.

ARCHITECTURE NOTE (interview talking point):
All persistence is isolated in this file. No other module imports sqlite3
directly. This means swapping SQLite for PostgreSQL or any other store
requires changing only this one file — the rest of the codebase is
completely unaware of how data is stored.
"""

import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

_temp_dir = os.environ.get("TMPDIR")
if not _temp_dir:
    _temp_dir = os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp"
DB_PATH = os.environ.get(
    "ALGOSCOPE_DB_PATH",
    os.path.join(_temp_dir, "algoscope.db"),
)

_db_initialized = False


def _to_utc_iso(value: str | None) -> str:
    """
    Normalize a timestamp to UTC ISO 8601 with a trailing "Z".

    WHY the explicit "Z": JavaScript reads a timestamp without a timezone as
    the viewer's LOCAL time, so the charts were shifted by the UTC offset.
    Naive values here come from SQLite's CURRENT_TIMESTAMP, which is UTC.
    Missing or malformed values (Bluesky clients set their own) become "now".
    """
    try:
        dt = datetime.fromisoformat(value or "")
    except ValueError:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create tables if they don't exist. Safe to call multiple times."""
    with _get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                text        TEXT    NOT NULL,
                label       TEXT    NOT NULL,
                score       REAL    NOT NULL,
                platform    TEXT    NOT NULL,
                query_term  TEXT    NOT NULL DEFAULT '',
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        try:
            conn.execute("ALTER TABLE posts ADD COLUMN query_term TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        # WHY an index: save_post() looks every post up by text.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_text ON posts (text)")
        conn.commit()


def _ensure_init() -> None:
    """Initialize DB once per process, not on every call."""
    global _db_initialized
    if not _db_initialized:
        init_db()
        _db_initialized = True


def save_post(
    text: str,
    label: str,
    score: float,
    platform: str,
    query_term: str = "",
    created_at: str | None = None,
) -> dict[str, Any]:
    """
    Insert a classified post, or update it if the same text is already stored.
    Returns the stored row.

    WHY update instead of insert: fetching the same terms twice returns mostly
    the same posts. Inserting them again counted one post many times in the
    toxic rate and the graph. Matching on text is the same rule the fetch step
    uses to drop duplicates within one batch.
    """
    _ensure_init()
    with _get_connection() as conn:
        existing = conn.execute("SELECT id FROM posts WHERE text = ?", (text,)).fetchone()
        if existing:
            post_id = existing["id"]
            conn.execute(
                "UPDATE posts SET label = ?, score = ? WHERE id = ?", (label, score, post_id)
            )
        else:
            post_id = conn.execute(
                "INSERT INTO posts (text, label, score, platform, query_term, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (text, label, score, platform, query_term, _to_utc_iso(created_at)),
            ).lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    return {**dict(row), "created_at": _to_utc_iso(row["created_at"])}


def get_recent_posts(limit: int = 100) -> list[dict[str, Any]]:
    """
    Return the most recently analyzed posts as a list of dicts, newest first.

    WHY order by id: created_at is when the author wrote the post, so an old
    post found by today's search would otherwise sink below yesterday's batch.
    """
    _ensure_init()
    with _get_connection() as conn:
        cursor = conn.execute(
            """
            SELECT id, text, label, score, platform, query_term, created_at
            FROM posts
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = cursor.fetchall()
    return [{**dict(row), "created_at": _to_utc_iso(row["created_at"])} for row in rows]


def get_post_count() -> int:
    """Return total number of posts in the DB."""
    _ensure_init()
    with _get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]


def seed_if_empty() -> None:
    """
    If the DB is empty (cold start or HF ephemeral filesystem wipe), fetch
    a small batch of real posts from Bluesky and classify them so the
    dashboard has data immediately without requiring the user to click FETCH.

    WHY this is safe now (it was disabled before):
    Previously this ran at module import time, triggering a model download
    before uvicorn bound to port 7860, killing the container with no logs.
    Now it is called from lifespan() AFTER the server is up and AFTER the
    classifier has loaded. A failure here is non-fatal.

    WHY 4 queries at limit=32 (not all queries at full limit):
    Seeding is best-effort background work. ~30 posts is enough to populate
    all dashboard widgets. Seeding all queries would add 10-30s to cold
    start time, unacceptable for a free-tier Space that restarts often.
    """
    _ensure_init()
    count = get_post_count()
    if count > 0:
        logger.info("seed_if_empty: DB has %d posts, skipping seed", count)
        return

    logger.info("seed_if_empty: DB is empty, seeding from Bluesky...")
    try:
        from app.ingestion import ALGOSPEAK_QUERIES, fetch_posts
        from app.model import ToxicityClassifier

        classifier = ToxicityClassifier()
        if not classifier.is_ready:
            logger.warning("seed_if_empty: classifier not ready, skipping seed")
            return

        seed_queries = ALGOSPEAK_QUERIES[:4]
        posts = fetch_posts(query=seed_queries[0], limit=32, queries=seed_queries)
        if not posts:
            logger.warning("seed_if_empty: no posts returned from Bluesky")
            return

        predictions = classifier.predict_batch([post.text for post in posts])

        for post, pred in zip(posts, predictions):
            save_post(
                text=post.text,
                label="toxic" if pred["score"] >= 0.70 else "non-toxic",
                score=pred["score"],
                platform="bluesky",
                query_term=post.query,
                created_at=post.created_at,
            )

        logger.info("seed_if_empty: seeded %d posts", len(predictions))
    except Exception as exc:
        # WHY catch-all: Bluesky credentials may not be set, the network may
        # be unavailable, or the model may not have loaded. The app must start
        # regardless - the user can always click FETCH manually.
        logger.warning("seed_if_empty: failed (non-fatal): %s", exc)
