from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker, with_loader_criteria

from .config import settings

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# Новые колонки в старых таблицах: create_all их не добавляет, поэтому дописываем сами (SQLite и Postgres)
NEW_COLUMNS = {
    "companies": {"niche": "VARCHAR(40)", "engaged_at": "TIMESTAMP", "tags": "VARCHAR(500)",
                  "next_step": "VARCHAR(300)", "next_at": "TIMESTAMP", "archived_at": "TIMESTAMP",
                  "campaign": "VARCHAR(40)"},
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


@event.listens_for(Session, "do_orm_execute")
def _hide_archived(state) -> None:
    """Архивные компании не видны ни страницам, ни задачам. Увидеть их можно только явно:
    execution_options(include_archived=True). Связи (письмо → компания) работают как раньше."""
    if (state.is_select and not state.is_column_load and not state.is_relationship_load
            and not state.execution_options.get("include_archived")):
        from .models import Company
        state.statement = state.statement.options(with_loader_criteria(
            Company, Company.archived_at.is_(None), include_aliases=True, propagate_to_loaders=False))


ARCHIVE_KEY = "archive_before_turkey"


def _archive_old_leads() -> None:
    """Один раз: все лиды, найденные до поиска по Турции, уходят в архив. Вернуть — archived_at = NULL."""
    from .models import KV, Company
    from .utils import utcnow
    with SessionLocal() as db:
        if db.get(KV, ARCHIVE_KEY):
            return
        now = utcnow()
        n = db.execute(Company.__table__.update().where(Company.__table__.c.archived_at.is_(None))
                       .values(archived_at=now)).rowcount
        db.add(KV(key=ARCHIVE_KEY, value={"at": now.isoformat(timespec="seconds"), "count": n}))
        db.commit()


def init_db() -> None:
    from . import models  # noqa: F401  регистрирует таблицы

    Base.metadata.create_all(engine)
    _ensure_columns()
    _archive_old_leads()
