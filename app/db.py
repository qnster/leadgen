from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker, with_loader_criteria

from .config import settings

_connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
# Supabase пускает немного соединений сразу, а при обновлении сервера старая и новая версии минуту работают вместе
_pool = {} if _connect_args else {"pool_size": 4, "max_overflow": 3, "pool_recycle": 600, "pool_timeout": 20}
engine = create_engine(settings.database_url, connect_args=_connect_args, pool_pre_ping=True, **_pool)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# Новые колонки в старых таблицах: create_all их не добавляет, поэтому дописываем сами (SQLite и Postgres)
NEW_COLUMNS = {
    "companies": {"niche": "VARCHAR(40)", "engaged_at": "TIMESTAMP", "tags": "VARCHAR(500)",
                  "next_step": "VARCHAR(300)", "next_at": "TIMESTAMP", "archived_at": "TIMESTAMP",
                  "campaign": "VARCHAR(40)", "owner_id": "INTEGER", "assigned_at": "TIMESTAMP", "staff": "VARCHAR(80)"},
    "events": {"user_id": "INTEGER"}, "lead_thread": {"user_id": "INTEGER"},
    "lead_notes": {"user_id": "INTEGER", "uid": "VARCHAR(40)", "hidden_at": "TIMESTAMP", "audio_secs": "INTEGER",
                   "audio_mime": "VARCHAR(40)", "audio_state": "VARCHAR(10)", "audio_kind": "VARCHAR(10)",
                   "source": "VARCHAR(80)", "link": "TEXT", "ru": "TEXT"},
    "messages": {"kind": "VARCHAR(20)", "variant": "VARCHAR(30)"},
    "replies": {"header_id": "VARCHAR(300)", "subject": "VARCHAR(300)"},
}


# Под главные запросы: списки по кампании и по менеджеру, напоминания, статистика
INDEXES = {
    "ix_companies_list": "companies (campaign, status, score)",
    "ix_companies_owner_status": "companies (owner_id, status)",
    "ix_events_company_kind": "events (company_id, kind)",
    "ix_events_user_kind": "events (user_id, kind, created_at)",
    "ix_events_kind_at": "events (kind, created_at)",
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
        if "lead_notes" in tables:
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_lead_notes_uid ON lead_notes (uid)"))
        for name, where in INDEXES.items():
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {where}"))


def _fill_staff() -> None:
    """Один раз: размер компании из audit в отдельную колонку."""
    from sqlalchemy import func, update

    from .models import KV, Company
    with SessionLocal() as db:
        if db.get(KV, "staff_filled"):
            return
        size = func.nullif(func.substr(Company.audit["camp"]["size"].as_string(), 1, 80), "")
        db.execute(update(Company).values(staff=size, updated_at=Company.updated_at).execution_options(synchronize_session=False))
        db.add(KV(key="staff_filled", value=True))
        db.commit()


@event.listens_for(Session, "do_orm_execute")
def _hide_archived(state) -> None:
    """Архивные компании не видны ни страницам, ни задачам. Увидеть их можно только явно:
    execution_options(include_archived=True). Связи (письмо → компания) работают как раньше."""
    if (state.is_select and not state.is_column_load and not state.is_relationship_load
            and not state.execution_options.get("include_archived")):
        from .models import Company
        state.statement = state.statement.options(with_loader_criteria(
            Company, Company.archived_at.is_(None), include_aliases=True, propagate_to_loaders=False))


@event.listens_for(Session, "do_orm_execute")
def _visible_only(state) -> None:
    """Менеджер видит только своих лидов: условие добавляется ко всем запросам компаний в его сессии."""
    owner = state.session.info.get("only_owner")
    if owner is not None and state.is_select and not state.is_column_load and not state.is_relationship_load:
        from .models import Company
        state.statement = state.statement.options(with_loader_criteria(
            Company, Company.owner_id == owner, include_aliases=True, propagate_to_loaders=False))


@event.listens_for(Session, "before_flush")
def _who_did_it(session, ctx, instances) -> None:
    """Подписывает события, заметки и сообщения именем того, кто вошёл, и записывает каждую смену статуса."""
    uid = session.info.get("uid")
    if uid is None:                      # фоновая задача, а не человек
        return
    from .models import Company, Event
    for c in [x for x in session.dirty if isinstance(x, Company)]:
        h = inspect(c).attrs.status.history
        if h.has_changes() and h.deleted and h.deleted[0] != c.status:
            session.add(Event(company_id=c.id, kind="status_change", meta={"from": h.deleted[0], "to": c.status}))
    for obj in session.new:
        if obj.__tablename__ in ("events", "lead_notes", "lead_thread") and obj.user_id is None:
            obj.user_id = uid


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


_size = {"at": 0.0, "mb": 0.0}


def db_full() -> bool:
    """В бесплатной базе 500 МБ. Голос перестаём принимать заранее, чтобы не остановилось всё остальное."""
    import time
    if engine.dialect.name != "postgresql":
        return False
    if time.time() - _size["at"] > 120:
        with engine.connect() as conn:
            _size.update(mb=(conn.scalar(text("SELECT pg_database_size(current_database())")) or 0) / 1e6, at=time.time())
    return _size["mb"] > settings.db_limit_mb


def init_db() -> None:
    from . import models  # noqa: F401  регистрирует таблицы

    Base.metadata.create_all(engine)
    _ensure_columns()
    if engine.dialect.name == "postgresql":          # пароли и голос не должны быть видны через API Supabase
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE team_users ENABLE ROW LEVEL SECURITY"))
            conn.execute(text("ALTER TABLE note_audio ENABLE ROW LEVEL SECURITY"))
            conn.execute(text("ALTER TABLE note_audio_part ENABLE ROW LEVEL SECURITY"))
            conn.execute(text("ALTER TABLE note_text ENABLE ROW LEVEL SECURITY"))
    _archive_old_leads()
    _fill_staff()
    from . import sync
    sync.setup()
