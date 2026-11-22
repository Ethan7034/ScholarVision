"""SQLAlchemy models and engine wiring.

v3.0 additions
  - SQLite concurrency hardening: WAL journal + a per-connection busy_timeout.
    The API and the worker are separate processes writing the same file, and
    the default rollback-journal mode fails with "database is locked" the
    moment they overlap.
  - Knowledge-base tables for cross-paper retrieval (RAG): ingested papers,
    text chunks with stored embeddings, an embedding cache keyed by chunk
    hash, and a meta row pinning the embedding provider/model/dimension so a
    provider switch can never silently mix incompatible vectors into one index.

Vector storage is deliberately plain BLOB + numpy rather than a SQLite vector
extension: the corpus is a few thousand chunks, brute-force cosine over that is
sub-millisecond, and it avoids shipping a loadable extension into every
process (and every Docker image) that touches the database.
"""

from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

from app.core.config import settings

# Configurable database URL; defaults to a local SQLite file. Switching to
# PostgreSQL is a .env change (DATABASE_URL), not a code change.
SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL
_IS_SQLITE = SQLALCHEMY_DATABASE_URL.startswith("sqlite")

_engine_kwargs = {"echo": False}
if _IS_SQLITE:
    # SQLite 的 check_same_thread 是它专属参数，其他数据库不能传
    _engine_kwargs["connect_args"] = {"check_same_thread": False}

engine = create_engine(SQLALCHEMY_DATABASE_URL, **_engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


if _IS_SQLITE:

    @event.listens_for(engine, "connect")
    def _apply_sqlite_pragmas(dbapi_connection, connection_record):
        """WAL once per file, busy_timeout on every connection.

        journal_mode persists in the file header but issuing it per connection
        is harmless and covers a database created by an older build.
        busy_timeout is strictly per-connection, so it must live here rather
        than at engine-creation time.
        """
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)


class PaperHistory(Base):
    __tablename__ = "paper_history"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)
    filename = Column(String)
    vlm_result = Column(Text)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# ----------------------------------------------------------------------
# Knowledge base (v3.0 RAG)
# ----------------------------------------------------------------------
class KbPaper(Base):
    """One ingested PDF. sha256 is the identity: re-ingesting is an update."""

    __tablename__ = "kb_paper"
    id = Column(Integer, primary_key=True, index=True)
    sha256 = Column(String(64), unique=True, index=True, nullable=False)
    title = Column(String, default="")
    source_url = Column(String, default="")
    page_count = Column(Integer, default=0)
    # pending / ready / failed -- set by the ingestion pipeline
    status = Column(String, default="pending", index=True)
    error = Column(Text, default="")
    ingested_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    chunks = relationship(
        "KbChunk", back_populates="paper", cascade="all, delete-orphan"
    )


class KbChunk(Base):
    """A ~800-token slice of one paper, with its optional embedding."""

    __tablename__ = "kb_chunk"
    id = Column(Integer, primary_key=True, index=True)
    paper_id = Column(
        ForeignKey("kb_paper.id", ondelete="CASCADE"), index=True, nullable=False
    )
    idx = Column(Integer, default=0)          # order within the paper
    text = Column(Text, nullable=False)
    section = Column(String, default="")      # heading path when known
    page = Column(Integer, default=0)         # 1-based; 0 = unknown
    # float32 little-endian bytes; NULL until embedded
    emb = Column(LargeBinary, nullable=True)
    emb_model = Column(String, default="")
    # sha256 of normalized text: join key into KbEmbedCache
    text_hash = Column(String(64), index=True, default="")

    paper = relationship("KbPaper", back_populates="chunks")


class KbEmbedCache(Base):
    """Embedding reuse across re-ingests: (text_hash, model) -> vector.

    Saves quota when the same corpus is reindexed, and keeps chunk vectors
    consistent with the exact model that produced them.
    """

    __tablename__ = "kb_embed_cache"
    id = Column(Integer, primary_key=True, index=True)
    text_hash = Column(String(64), index=True, nullable=False)
    model = Column(String, nullable=False)
    dim = Column(Integer, nullable=False)
    vec = Column(LargeBinary, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class KbMeta(Base):
    """Single-row-per-key store pinning the active embedding configuration."""

    __tablename__ = "kb_meta"
    key = Column(String, primary_key=True)
    value = Column(Text, default="")


# ----------------------------------------------------------------------
# Schema bootstrap
#
# Wrapped in try/except because API and worker can start simultaneously and
# race on CREATE TABLE. Whoever loses the race is fine: the schema already
# exists by the time they query it. FTS5 virtual tables cannot be declared
# through the ORM, so they are created separately in kb_schema.
# ----------------------------------------------------------------------
def init_db() -> None:
    from app.services.kb_schema import ensure_fts_schema

    try:
        Base.metadata.create_all(bind=engine)
    except Exception:  # pragma: no cover - concurrent startup race
        Base.metadata.create_all(bind=engine)
    ensure_fts_schema(engine)


init_db()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
