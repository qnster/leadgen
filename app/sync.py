"""Обмен базой с программой на компьютере владельца (app/desktop.py).

Сервер помнит, какие строки менялись: триггеры в базе отмечают их в sync_rows, поэтому отметка не зависит от кода.
Компьютер присылает свои действия теми же запросами, что и браузер (ключ в заголовке), и забирает изменённые строки."""
import base64
import contextvars
import hashlib
import json
import logging
import re
import secrets
import zlib
from datetime import date, datetime, timedelta

from sqlalchemy import JSON, MetaData, delete, func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import utils
from .models import KV, Base, SyncOp, SyncRow, User

log = logging.getLogger("sync")
SKIP = {"sync_rows", "sync_ops"}                              # служебные таблицы не передаём
SKIP_KEYS = {"devices", "sync_epoch"}
SECRET = {"backup": ("hash",), "mailing": ("url", "key", "secret", "token")}   # эти поля с сервера не уходят
DEVICES, EPOCH = "devices", "sync_epoch"
LOCAL_ID = 1_000_000_000                                      # номера строк, созданных на компьютере до отправки


def tables() -> dict:
    return {t.name: t for t in Base.metadata.sorted_tables if t.name not in SKIP}


def pk(t):
    return list(t.primary_key.columns)[0]


# ------------------------------------------------------------------ какие строки менялись

def watch(conn, have_epoch: bool) -> None:
    """Триггеры на все таблицы. Ставим один раз: повторная установка ждала бы, пока старая версия отпустит таблицы."""
    if conn.dialect.name == "postgresql":
        done = set(conn.scalars(text("SELECT tgname FROM pg_trigger WHERE tgname LIKE 'sync\\_%'")))
        conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        conn.execute(text("ALTER TABLE sync_rows ENABLE ROW LEVEL SECURITY"))
        conn.execute(text("ALTER TABLE sync_ops ENABLE ROW LEVEL SECURITY"))
        for name, t in tables().items():
            if f"sync_{name}" in done:
                continue
            k = pk(t).name
            conn.execute(text(f"""CREATE OR REPLACE FUNCTION sync_mark_{name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                  INSERT INTO sync_rows (tbl, pk, xid)
                  VALUES ('{name}', (CASE WHEN TG_OP = 'DELETE' THEN OLD.{k} ELSE NEW.{k} END)::text, pg_current_xact_id()::text::bigint)
                  ON CONFLICT (tbl, pk) DO UPDATE SET xid = excluded.xid;
                  RETURN NULL;
                END $$"""))
            conn.execute(text(f"CREATE TRIGGER sync_{name} AFTER INSERT OR UPDATE OR DELETE ON {name} FOR EACH ROW EXECUTE FUNCTION sync_mark_{name}()"))
    else:
        for name, t in tables().items():
            for op, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
                conn.execute(text(f"""CREATE TRIGGER IF NOT EXISTS sync_{name}_{op.lower()} AFTER {op} ON {name} BEGIN
                    INSERT INTO sync_rows (tbl, pk, xid) VALUES ('{name}', CAST({row}.{pk(t).name} AS TEXT),
                        (SELECT coalesce(max(xid), 0) + 1 FROM sync_rows))
                    ON CONFLICT (tbl, pk) DO UPDATE SET xid = (SELECT coalesce(max(xid), 0) + 1 FROM sync_rows); END"""))
    if not have_epoch:                                        # другая база на сервере: компьютер заберёт всё заново
        conn.execute(insert(KV.__table__).values(key=EPOCH, value=secrets.token_hex(8), updated_at=utils.utcnow()))


def setup() -> None:
    from .db import SessionLocal, engine
    try:
        with SessionLocal() as db:
            have = db.get(KV, EPOCH) is not None
        with engine.begin() as conn:
            watch(conn, have)
    except Exception:                                         # сервер должен подняться в любом случае, поставим в следующий раз
        log.exception("sync triggers")


def ready() -> bool:
    """Без отметок об изменениях обмен отдавал бы всю базу каждый раз, поэтому ждём, пока они встанут."""
    from .db import SessionLocal
    for _ in range(2):
        with SessionLocal() as db:
            if db.get(KV, EPOCH):
                return True
        setup()
    return False


def cursor(conn) -> int:
    """Всё, что записано позже этой отметки, попадёт в следующий обмен. Незаконченные записи тоже не потеряются."""
    if conn.dialect.name == "postgresql":
        return conn.scalar(text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint"))
    return (conn.scalar(select(func.max(SyncRow.xid))) or 0) + 1


# ------------------------------------------------------------------ сервер → компьютер

def _plain(v):
    if isinstance(v, (bytes, memoryview)):
        return {"$b": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, datetime):
        return {"$t": v.isoformat()}
    if isinstance(v, date):
        return {"$d": v.isoformat()}
    return v


READ = {"$b": base64.b64decode, "$t": datetime.fromisoformat, "$d": date.fromisoformat}


def _value(v):
    if isinstance(v, dict) and len(v) == 1 and (k := next(iter(v))) in READ:
        return READ[k](v[k])
    return v


def _clean(name: str, row: dict) -> dict | None:
    row = dict(row)
    if name == "kv":
        if row["key"] in SKIP_KEYS:
            return None
        if row["key"] in SECRET and isinstance(row["value"], dict):
            row["value"] = {k: ("•" if k in SECRET[row["key"]] and v else v) for k, v in row["value"].items()}
    if name == "team_users":
        row["password_hash"] = row["password_hash"] and "•"   # пароли сотрудников с сервера не уходят, видно только, что пароль есть
    return row


HEAVY = {"note_audio_part", "shots", "note_audio"}


def _lines(since: int | None, epoch: str, refresh: list):
    from .db import engine
    pg = engine.dialect.name == "postgresql"
    all_t, n = tables(), 0

    def out(name, row):
        nonlocal n
        row = _clean(name, row)
        if row is None:
            return None
        n += 1
        return json.dumps({"t": name, "r": {k: _plain(v) for k, v in row.items()}}, ensure_ascii=False, separators=(",", ":"))
    with engine.connect() as conn:
        if pg:                                                # всё на один момент времени
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        now = conn.scalar(select(KV.value).where(KV.key == EPOCH))
        full = since is None or epoch != now
        yield json.dumps({"start": {"cursor": cursor(conn), "epoch": now, "full": full}})
        if full:
            for name, t in all_t.items():
                q = conn.execution_options(stream_results=True, yield_per=3 if name in HEAVY else 100).execute(select(t).order_by(pk(t)))
                for row in q.mappings():
                    if line := out(name, row):
                        yield line
        else:
            want: dict[str, set] = {}
            for name, key in conn.execute(select(SyncRow.tbl, SyncRow.pk).where(SyncRow.xid >= since)):
                want.setdefault(name, set()).add(key)
            for name, key in refresh:                         # что трогали на компьютере: верной считаем строку сервера
                want.setdefault(name, set()).add(str(key))
            for name, t in all_t.items():
                num = pk(t).type.python_type is int
                keys = sorted(int(k) if num else k for k in want.get(name, ()) if not num or re.fullmatch(r"\d{1,15}", k))
                step = 3 if name in HEAVY else 100
                for i in range(0, len(keys), step):
                    part = keys[i:i + step]
                    seen = set()
                    for row in conn.execute(select(t).where(pk(t).in_(part))).mappings():
                        seen.add(row[pk(t).name])
                        if line := out(name, row):
                            yield line
                    gone = [k for k in part if k not in seen]
                    if gone:
                        n += 1
                        yield json.dumps({"t": name, "del": gone})
    yield json.dumps({"end": n})


def stream(since: int | None, epoch: str, refresh: list):
    z = zlib.compressobj(5, zlib.DEFLATED, 31)
    for line in _lines(since, epoch, refresh):
        if part := z.compress(line.encode() + b"\n"):
            yield part
    yield z.flush()


# ------------------------------------------------------------------ компьютеры, которым разрешён обмен

def devices(db: Session) -> dict:
    return dict(getattr(db.get(KV, DEVICES, populate_existing=True), "value", None) or {})


def _save_devices(db: Session, d: dict) -> None:
    db.merge(KV(key=DEVICES, value=d))
    db.commit()


def link(db: Session, digest: str, name: str, uid: int) -> None:
    _save_devices(db, {**devices(db), digest: {"name": name[:60], "uid": uid, "since": utils.utcnow().isoformat(timespec="seconds")}})


def unlink(db: Session, digest: str) -> None:
    _save_devices(db, {k: v for k, v in devices(db).items() if k != digest})


def owner_of(db: Session, key: str):
    """Чей это компьютер. Только действующий суперадмин: заблокировали человека, закрылся и его компьютер."""
    from .team import OWNER
    d = devices(db).get(hashlib.sha256(key.encode()).hexdigest()) if 20 <= len(key) <= 100 else None
    if not d:
        return None
    u = OWNER if d["uid"] == 0 else db.get(User, d["uid"])
    return u if u and u.active and u.role == "superadmin" else None


# ------------------------------------------------------------------ действия с компьютера

def _enter(key: str, op: str):
    """(кто, что делать с действием): new, repeat — уже выполнено, busy — выполняется прямо сейчас."""
    from .db import SessionLocal
    with SessionLocal() as db:
        user = owner_of(db, key)
        if not user or not op:
            return user, "new"
        now = utils.utcnow()
        try:
            db.add(SyncOp(id=op, at=now))
            db.commit()
            if secrets.randbelow(50) == 0:
                db.execute(delete(SyncOp).where(SyncOp.at < now - timedelta(days=120)))
                db.commit()
            return user, "new"
        except IntegrityError:
            db.rollback()
        row = db.get(SyncOp, op)
        if row and row.done:
            return user, "repeat"
        if row and row.at > now - timedelta(minutes=3):
            return user, "busy"
        if row:
            row.at = now
            db.commit()
        return user, "new"


def _finish(op: str, good: bool) -> None:
    from .db import SessionLocal
    with SessionLocal() as db:
        row = db.get(SyncOp, op)
        if row:
            if good:
                row.done = True
            else:
                db.delete(row)
            db.commit()


class DeviceAccess:
    """Запрос с ключом компьютера идёт как запрос его владельца. Время действия берём с компьютера: он мог быть без сети."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        head = {k: v for k, v in scope.get("headers") or [] if k in (b"x-device-key", b"x-op-id", b"x-op-time")}
        if scope["type"] != "http" or b"x-device-key" not in head:
            return await self.app(scope, receive, send)
        from starlette.concurrency import run_in_threadpool
        from starlette.responses import JSONResponse
        from .team import sign_in
        op = head.get(b"x-op-id", b"").decode("latin-1")
        if op and not re.fullmatch(r"[0-9a-f-]{32,36}", op):
            return await JSONResponse({"device": True}, 400)(scope, receive, send)
        user, state = await run_in_threadpool(_enter, head[b"x-device-key"].decode("latin-1"), op)
        if not user:
            return await JSONResponse({"device": False}, 403)(scope, receive, send)
        if state == "busy":
            return await JSONResponse({"device": True}, 425)(scope, receive, send)
        if state == "repeat" and not scope["path"].startswith("/notes/"):   # заметки и так принимаются один раз, а нужен их номер
            return await JSONResponse({"ok": True, "repeat": True}, headers={"x-device": "ok"})(scope, receive, send)
        sign_in(scope["session"], user)
        scope["device"] = user
        now, at = utils.utcnow(), None
        if op:
            try:
                at = datetime.fromtimestamp(int(head.get(b"x-op-time", b"0")) / 1000, utils.timezone.utc).replace(tzinfo=None)
            except (ValueError, OverflowError, OSError):
                at = now
            at = at if now - timedelta(days=90) < at < now else now
        token = utils.ACT_AT.set(at)
        code = 500

        async def answer(m):
            nonlocal code
            if m["type"] == "http.response.start":
                code = m["status"]
                from urllib.parse import quote
                extra = [(b"x-device", b"ok")]
                if scope["session"].get("flash"):
                    extra.append((b"x-flash", quote(str(scope["session"]["flash"])[:600]).encode()))
                scope["session"].clear()                      # вход живёт только один запрос: отключили компьютер — доступа нет
                m = {**m, "headers": [*m.get("headers", []), *extra]}
            await send(m)
        try:
            await self.app(scope, receive, answer)
        finally:
            utils.ACT_AT.reset(token)
            if op:
                await run_in_threadpool(_finish, op, code < 500)


def outdated(db: Session, cid: int) -> bool:
    """Действие с компьютера пришло с опозданием, а статус лида с тех пор уже сменил кто-то другой."""
    from .models import Event
    at = utils.ACT_AT.get()
    return at is not None and db.scalar(select(func.count()).select_from(Event).where(
        Event.company_id == cid, Event.kind == "status_change", Event.created_at > at)) > 0


# ------------------------------------------------------------------ запись на компьютере

def _tables_plain() -> dict:
    meta, out = MetaData(), {}
    for name, t in tables().items():
        c = t.to_metadata(meta)
        for col in c.columns:
            if isinstance(col.type, JSON):
                col.type = JSON(none_as_null=True)
        out[name] = c
    return out


def apply(conn, lines, mark: int) -> dict:
    """Записывает ответ сервера в базу компьютера одним куском: всё или ничего. Возвращает отметку для следующего раза."""
    all_t, start, n, end = _tables_plain(), None, 0, None
    batch, name = [], ""
    newer = conn.execute(select(SyncRow.tbl, SyncRow.pk, SyncRow.xid).where(SyncRow.xid > mark)).all()

    def save():
        if batch:
            conn.execute(all_t[name].insert().prefix_with("OR REPLACE"), batch)
            batch.clear()
    for line in lines:
        x = json.loads(line)
        if start is None:
            start = x["start"]
            if start["full"]:
                for t in reversed(list(all_t.values())):
                    conn.execute(t.delete())
        elif "end" in x:
            end = x["end"]
        else:
            n += 1
            t = all_t.get(x["t"])
            if t is None:                                     # на сервере версия новее, программа обновится при выходе
                continue
            if "del" in x:
                save()
                conn.execute(t.delete().where(pk(t).in_(x["del"])))
                continue
            row = {c.name: _value(x["r"].get(c.name)) for c in t.columns}
            if x["t"] != name or len(batch) >= 100:
                save()
            name = x["t"]
            batch.append(row)
    save()
    if end is None or end != n:
        raise ValueError("ответ сервера пришёл не целиком")
    conn.execute(delete(SyncRow))                             # эти строки теперь как на сервере
    if newer:
        conn.execute(insert(SyncRow), [{"tbl": a, "pk": b, "xid": c} for a, b, c in newer])
    return {**start, "rows": n}


def touched(conn) -> tuple[int, list]:
    rows = conn.execute(select(SyncRow.tbl, SyncRow.pk, SyncRow.xid)).all()
    return max((x for _, _, x in rows), default=0), [[a, b] for a, b, _ in rows]
