"""Database model and session setup (SQLite now, PostgreSQL-compatible later).

All datetimes are stored as naive UTC.
"""

import os
import re
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, Integer, String, Text, create_engine, inspect, select,
                        text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "outbreaks.db"
SQLITE_LOCK_TIMEOUT_SECONDS = 30  # wait this long for another process's write instead of failing

_default_factory: sessionmaker | None = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Article(Base):
    __tablename__ = "articles"

    # Collection
    article_id: Mapped[int] = mapped_column(primary_key=True)
    headline: Mapped[str] = mapped_column(Text)                          # cleaned (no "| City News - Site" suffix);
                                                                         # English translation for other languages
    source_name: Mapped[str] = mapped_column(String(200), index=True)
    article_url: Mapped[str] = mapped_column(String(2000), unique=True)  # canonical URL (from the page if valid)
    link_url: Mapped[str] = mapped_column(String(2000), index=True)      # link as found in the listing (normalised)
    collection_method: Mapped[str] = mapped_column(String(60))           # e.g. "rss,keyword_page" (all that found it)
    listing_url: Mapped[str | None] = mapped_column(String(2000))        # feed, sitemap or keyword page it came from
    published_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # UTC
    date_source: Mapped[str | None] = mapped_column(String(20))          # listing (feed/sitemap) or page
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    excerpt: Mapped[str | None] = mapped_column(Text)  # RSS summary/description

    # Full-text extraction
    article_text: Mapped[str | None] = mapped_column(Text)             # as published (original language)
    extraction_status: Mapped[str | None] = mapped_column(String(20))  # ok/no_text/blocked/unavailable/failed
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)  # fingerprint of article_text

    # Language and translation (articles not in English; translate.py)
    language: Mapped[str | None] = mapped_column(String(8), index=True)   # ISO 639-1; empty = English (older rows)
    headline_original: Mapped[str | None] = mapped_column(Text)           # headline as published
    translation: Mapped[list | None] = mapped_column(JSON)                # [{"source": sentence, "english": ...}]
                                                                          # for the sentences that were translated

    # Keyword matching (headline and article text only)
    disease_tags: Mapped[list | None] = mapped_column(JSON)      # every disease whose keywords matched
    matched_keywords: Mapped[dict | None] = mapped_column(JSON)  # {"Dengue": {"headline": [...], "text": [...]}}

    # Automatic relevance and event classification (relevance.py)
    relevance: Mapped[str | None] = mapped_column(String(20), index=True)  # relevant/irrelevant
    content_type: Mapped[str | None] = mapped_column(String(30))  # outbreak_report/public_health_response/research/...
    event_status: Mapped[str | None] = mapped_column(String(20))  # new/suspected/historical/unclear
    relevant_diseases: Mapped[list | None] = mapped_column(JSON)  # diseases the reported event is about
    relevance_reasons: Mapped[list | None] = mapped_column(JSON)  # why the classifier decided this

    # Same story from several publishers shares a story_id (= article_id of its first article)
    story_id: Mapped[int | None] = mapped_column(Integer, index=True)

    # Manual review by a user; never changed by the classifier
    relevance_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/relevant/irrelevant

    # Outbreak location (location.py)
    country: Mapped[str | None] = mapped_column(String(100), index=True)  # "India", a foreign country, or empty
    state: Mapped[str | None] = mapped_column(String(100), index=True)
    district: Mapped[str | None] = mapped_column(String(100))
    locality: Mapped[str | None] = mapped_column(String(200))
    latitude: Mapped[float | None] = mapped_column(Float)    # of the most specific supported level
    longitude: Mapped[float | None] = mapped_column(Float)
    location_level: Mapped[str | None] = mapped_column(String(20))       # state/district/locality/country
    location_text: Mapped[str | None] = mapped_column(Text)              # the article's own words for the place
    location_confidence: Mapped[str | None] = mapped_column(String(20))  # high/medium/low/none
    location_review: Mapped[bool | None] = mapped_column(Boolean)        # needs a person to check
    location_source: Mapped[str | None] = mapped_column(String(20))      # reference / nominatim
    location_reasons: Mapped[list | None] = mapped_column(JSON)
    location_candidates: Mapped[list | None] = mapped_column(JSON)       # every Indian place considered
    # Local Government Directory codes of the location (lgd.py); sub-district and village only when uniquely identified
    state_lgd_code: Mapped[int | None] = mapped_column(Integer, index=True)
    district_lgd_code: Mapped[int | None] = mapped_column(Integer, index=True)
    subdistrict_lgd_code: Mapped[int | None] = mapped_column(Integer)
    village_lgd_code: Mapped[int | None] = mapped_column(Integer)


class OfficialReport(Base):
    """One outbreak record from an official surveillance report (IDSP weekly outbreak reports, NCDC)."""

    __tablename__ = "official_reports"

    report_id: Mapped[str] = mapped_column(String(60), primary_key=True)   # IDSP unique ID, e.g. AS/BAJ/2026/34/1369
    source_name: Mapped[str] = mapped_column(String(200))
    report_url: Mapped[str] = mapped_column(String(2000), index=True)     # the weekly PDF
    report_year: Mapped[int] = mapped_column(Integer)
    report_week: Mapped[int] = mapped_column(Integer)
    state: Mapped[str | None] = mapped_column(String(100), index=True)
    district: Mapped[str | None] = mapped_column(String(100))
    disease_raw: Mapped[str | None] = mapped_column(Text)                 # as written in the report
    diseases: Mapped[list | None] = mapped_column(JSON)                   # configured diseases it maps to
    cases: Mapped[int | None] = mapped_column(Integer)
    deaths: Mapped[int | None] = mapped_column(Integer)
    onset_date: Mapped[date | None] = mapped_column(Date)
    reported_date: Mapped[date | None] = mapped_column(Date, index=True)
    status: Mapped[str | None] = mapped_column(String(100))
    action_taken: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    location_level: Mapped[str | None] = mapped_column(String(20))       # district / state
    location_confidence: Mapped[str | None] = mapped_column(String(20))
    state_lgd_code: Mapped[int | None] = mapped_column(Integer, index=True)      # Local Government Directory
    district_lgd_code: Mapped[int | None] = mapped_column(Integer, index=True)
    subdistrict_lgd_code: Mapped[int | None] = mapped_column(Integer)
    village_lgd_code: Mapped[int | None] = mapped_column(Integer)
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SeenLink(Base):
    """Links that were checked but not stored, so later runs don't download them again.
    fetch_failed links are retried until `attempts` reaches the limit."""

    __tablename__ = "seen_links"

    url: Mapped[str] = mapped_column(String(2000), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(20))  # no_keyword/too_old/duplicate/fetch_failed
    attempts: Mapped[int | None] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GeocodeCache(Base):
    """Nominatim answers, so each place is looked up once ({} = looked up, nothing found)."""

    __tablename__ = "geocode_cache"

    query: Mapped[str] = mapped_column(String(500), primary_key=True)
    result: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ListingStatus(Base):
    """Last result of each listing (feed, sitemap, archive, keyword-page template).
    A listing that has never been read in depth (deep_read_at is empty) is read in depth on the
    next run: archives over the lookback window, keyword pages over several pages."""

    __tablename__ = "listing_status"

    url: Mapped[str] = mapped_column(String(2000), primary_key=True)
    source_name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))  # rss/sitemap/archive/keyword_page
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime)
    deep_read_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)


class CollectionRun(Base):
    """One collection run (scheduled or manual), for monitoring and 'last refresh' display."""

    __tablename__ = "collection_runs"

    run_id: Mapped[int] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(String(20), default="incremental")  # backfill/catch-up/incremental
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    # running / success / partial / failed; skipped (another run was in progress); reprocessed (reprocess.py)
    status: Mapped[str] = mapped_column(String(20), default="running")
    config_hash: Mapped[str | None] = mapped_column(String(64))  # of the configuration (collector.config_hash)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime)  # updated while the run is alive
    stats: Mapped[dict | None] = mapped_column(JSON)
    errors: Mapped[list | None] = mapped_column(JSON)  # [{"source": ..., "url": ..., "error": ...}]


def last_successful_run(session, full_only: bool = False) -> CollectionRun | None:
    """Most recent run that completed (fully or with some failed listings). full_only: leave out quick runs
    ("Refresh now", feeds and news sitemaps only), which do not count when deciding whether to catch up."""
    query = select(CollectionRun).where(CollectionRun.status.in_(["success", "partial"]))
    if full_only:
        query = query.where(CollectionRun.mode != "quick")
    return session.scalars(query.order_by(CollectionRun.finished_at.desc()).limit(1)).first()


def get_session_factory(db_url: str | None = None) -> sessionmaker:
    """Session factory for db_url; otherwise for the OUTBREAK_DB_URL environment variable (e.g.
    postgresql+psycopg://user:pass@host/db) or data/outbreaks.db. The default is created once per process."""
    global _default_factory
    if db_url is None and _default_factory is not None:
        return _default_factory
    env_url = os.environ.get("OUTBREAK_DB_URL")
    url = db_url or env_url or f"sqlite:///{DEFAULT_DB_PATH}"
    if db_url is None and not env_url:
        DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Hosted PostgreSQL (e.g. Neon) gives "postgresql://..." URLs; SQLAlchemy needs the driver named
    url = re.sub(r"^postgres(?:ql)?://", "postgresql+psycopg://", url)
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"timeout": SQLITE_LOCK_TIMEOUT_SECONDS})
    else:   # a hosted server closes idle connections: check each one before use. No prepared statements, which
        # a connection pooler in front of the database (e.g. Neon's) may not keep between transactions.
        engine = create_engine(url, pool_pre_ping=True, pool_recycle=300, connect_args={"prepare_threshold": None})
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    factory = sessionmaker(engine)
    if db_url is None:
        _default_factory = factory
    return factory


def _add_missing_columns(engine) -> None:
    """Add columns that were added to the models after the database was created (nullable only)."""
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    col_type = column.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {col_type}'))
