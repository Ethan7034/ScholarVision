"""
FTS5 virtual-table schema for knowledge-base keyword search (BM25 half of the
hybrid retriever).

Virtual tables cannot be expressed through SQLAlchemy declarative models, so
this module issues raw DDL: an external-content FTS index over kb_chunk.text
plus insert/update/delete triggers that keep it in step with the content
table. External content means FTS stores no duplicate copy of the text --
only the index.

ensure_fts_schema() is called from database.init_db() on every process start;
all statements are IF NOT EXISTS, and a one-time rebuild re-syncs the index
whenever a data/rowid divergence is detected.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine

_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunk_fts USING fts5(
    text,
    content='kb_chunk',
    content_rowid='id',
    tokenize='unicode61'
)
"""

_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS kb_chunk_ai AFTER INSERT ON kb_chunk BEGIN
        INSERT INTO kb_chunk_fts(rowid, text) VALUES (new.id, new.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS kb_chunk_ad AFTER DELETE ON kb_chunk BEGIN
        INSERT INTO kb_chunk_fts(kb_chunk_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS kb_chunk_au AFTER UPDATE ON kb_chunk BEGIN
        INSERT INTO kb_chunk_fts(kb_chunk_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
        INSERT INTO kb_chunk_fts(rowid, text) VALUES (new.id, new.text);
    END
    """,
)


def ensure_fts_schema(engine: Engine) -> None:
    """Create the FTS index and sync triggers; idempotent across restarts."""
    with engine.begin() as conn:
        conn.execute(text(_FTS_DDL))
        for ddl in _TRIGGERS:
            conn.execute(text(ddl))

        # Triggers only index rows inserted after they exist. If the content
        # table is ahead of the index (schema upgrade on an existing corpus),
        # rebuild once so BM25 covers every chunk.
        indexed = conn.execute(
            text("select count(*) from kb_chunk_fts")
        ).scalar_one()
        chunks = conn.execute(text("select count(*) from kb_chunk")).scalar_one()
        if indexed != chunks:
            conn.execute(
                text("insert into kb_chunk_fts(kb_chunk_fts) values('rebuild')")
            )
