"""Copy the local SQLite database into another database (e.g. a hosted PostgreSQL), table by table.

    python -m outbreak_monitor.copy_db            # into OUTBREAK_DB_URL (from the environment or .env)

The target must be empty: the copy stops if any of its tables already has rows. IDs are kept, and PostgreSQL's
ID counters are moved past them so new rows continue from there."""
import os
import sys
from pathlib import Path

from sqlalchemy import func, insert, select, text

from outbreak_monitor.db import DEFAULT_DB_PATH, Base, get_session_factory

BATCH = 500


def env_url() -> str | None:
    """OUTBREAK_DB_URL from the environment, or from a .env file in the project folder."""
    if os.environ.get("OUTBREAK_DB_URL"):
        return os.environ["OUTBREAK_DB_URL"]
    env = Path(__file__).resolve().parent.parent / ".env"
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() else []:
        key, _, value = line.partition("=")
        if key.strip() == "OUTBREAK_DB_URL":
            return value.strip().strip('"').strip("'")
    return None


def copy(source_url: str, target_url: str) -> dict[str, int]:
    source = get_session_factory(source_url).kw["bind"]
    target = get_session_factory(target_url).kw["bind"]
    with target.connect() as conn:
        filled = [t.name for t in Base.metadata.sorted_tables if conn.scalar(select(func.count()).select_from(t))]
    if filled:
        raise SystemExit(f"The target database already has data in: {', '.join(filled)}. Nothing copied.")
    counts = {}
    with source.connect() as src, target.begin() as dst:
        for table in Base.metadata.sorted_tables:
            rows = [dict(r._mapping) for r in src.execute(select(table))]
            for i in range(0, len(rows), BATCH):
                dst.execute(insert(table), rows[i:i + BATCH])
            counts[table.name] = len(rows)
            if target.dialect.name == "postgresql":   # continue the ID counter after the copied IDs
                for column in table.primary_key.columns:
                    if column.autoincrement is True or (column.autoincrement == "auto" and
                                                        column.type.python_type is int):
                        dst.execute(text(f"SELECT setval(pg_get_serial_sequence('{table.name}', '{column.name}'), "
                                         f"COALESCE((SELECT MAX({column.name}) FROM {table.name}), 0) + 1, false)"))
    return counts


def main():
    url = env_url()
    if not url:
        sys.exit("Set OUTBREAK_DB_URL (or put it in .env) to the database to copy into.")
    counts = copy(f"sqlite:///{DEFAULT_DB_PATH}", url)
    for name, n in counts.items():
        print(f"{name:20} {n:7,} rows")


if __name__ == "__main__":
    main()
