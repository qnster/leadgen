from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# Новые колонки в старых таблицах: create_all их не добавляет, поэтому дописываем сами (SQLite и Postgres)
NEW_COLUMNS = {
    "companies": {"niche": "VARCHAR(40)", "engaged_at": "TIMESTAMP", "tags": "VARCHAR(500)",
                  "next_step": "VARCHAR(300)", "next_at": "TIMESTAMP"},
    "messages": {"kind": "VARCHAR(20)", "variant": "VARCHAR(30)"},
    "replies": {"header_id": "VARCHAR(300)", "subject": "VARCHAR(300)"},
}


def _ensure_columns() -> None:
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    with engine.begin() as conn:
        for table, cols in NEW_COLUMNS.items():
            if table not in tables:
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def init_db() -> None:
    from . import models  # noqa: F401  регистрирует таблицы

    Base.metadata.create_all(engine)
    _ensure_columns()
