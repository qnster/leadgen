"""Сотрудники: вход, права, назначение лидов и статистика.

Роли: superadmin видит и может всё; manager — только «Новые» и «В работе», и только назначенные ему лиды.
Владелец входит паролем ADMIN_PASSWORD (без логина), в таблице сотрудников его нет, его номер — 0.

Права проверяются в одном месте, access(): менеджеру закрыто всё, чего нет в MANAGER_ROUTES. Чужие лиды отсекает
ещё и база: db.info["only_owner"] добавляет условие ко всем запросам компаний (см. db._visible_only).
"""
import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, insert, or_, select, update
from sqlalchemy.orm import Session

from .campaigns import NOT_STARTED, STAGES
from .models import KV, STATUS_LABELS, Company, Event, LeadNote, ThreadMessage, User  # noqa: F401
from .utils import utcnow

ZONE = ZoneInfo("Europe/Istanbul")
ROLES = {"manager": "Менеджер", "superadmin": "Суперадмин"}
OWNER = SimpleNamespace(id=0, name="Владелец", login="", role="superadmin", active=True)
MIN_PASSWORD = 10

MANAGER_ROUTES = {
    ("GET", "/"), ("GET", "/leads"), ("GET", "/leads/{cid}"), ("GET", "/leads/rows"), ("GET", "/leads/{cid}/card"), ("GET", "/leads/{cid}/shot.jpg"), ("GET", "/install"), ("GET", "/stats"), ("GET", "/about"), ("GET", "/about/img/{name}.webp"), ("GET", "/about/video/{v}.mp4"), ("GET", "/about/portfolio"), ("GET", "/about/offers"), ("GET", "/about/offers/{oid}/{lang}.pdf"),
    ("POST", "/leads/{cid}/status"), ("POST", "/leads/{cid}/check"), ("POST", "/leads/{cid}/contact-sent"),
    ("POST", "/leads/{cid}/contact-add"), ("POST", "/leads/{cid}/log"), ("POST", "/leads/{cid}/awaiting"),
    ("POST", "/leads/{cid}/next"), ("POST", "/leads/{cid}/tags"),
    ("POST", "/notes/sync"), ("POST", "/notes/audio"), ("POST", "/notes/{nid}/hide"), ("GET", "/notes/{nid}/audio"),
    ("GET", "/notes/{nid}/text"), ("POST", "/notes/{nid}/text"),
}
MANAGER_STATUSES = list(STAGES)


# ------------------------------------------------------------------ пароли и вход

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        _, salt, digest = (stored or "").split("$")
    except ValueError:
        salt, digest = "00" * 16, ""            # считаем хеш и для несуществующих, чтобы время ответа их не выдавало
    got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return secrets.compare_digest(got, digest)


_FAILS: dict[str, list[float]] = {}


def blocked(key: str) -> bool:
    """10 неудачных попыток за 15 минут — пауза."""
    now = time.time()
    _FAILS[key] = [t for t in _FAILS.get(key, []) if now - t < 900]
    if not _FAILS[key]:
        del _FAILS[key]
        return False
    return len(_FAILS[key]) >= 10


def failed(key: str) -> None:
    if len(_FAILS) > 5000:
        _FAILS.clear()
    _FAILS.setdefault(key, []).append(time.time())


def valid_login(login: str) -> bool:
    return re.fullmatch(r"[a-z0-9._+@-]{3,120}", login) is not None


def set_password(user: User, password: str) -> None:
    user.password_hash = hash_password(password)
    user.session_ver = (user.session_ver or 0) + 1            # старые входы больше не действуют


def sign_in(session: dict, user) -> None:
    session.clear()
    session.update(ok=True, uid=user.id, ver=getattr(user, "session_ver", 0) or 0)


def current(db: Session, session: dict):
    """(кто вошёл, от чьего лица смотрит) или (None, None)."""
    if not session.get("ok"):
        return None, None
    uid = session.get("uid", 0)                               # у входов до появления сотрудников номера нет: это владелец
    real = OWNER if uid == 0 else db.get(User, uid)
    if not real or not real.active or (uid and session.get("ver") != (real.session_ver or 0)):
        session.clear()
        return None, None
    if uid and (not real.seen_at or real.seen_at < utcnow() - timedelta(minutes=5)):
        real.seen_at = utcnow()
        db.commit()
    acting = None
    if real.role == "superadmin" and session.get("view_as"):
        acting = db.get(User, session["view_as"])
        if not acting or not acting.active or acting.role != "manager":
            session.pop("view_as", None)
            acting = None
    return real, acting or real


def access(db: Session, user, method: str, path: str, params: dict) -> bool:
    if user.role == "superadmin":
        return True
    db.info["only_owner"] = user.id
    if ("GET" if method == "HEAD" else method, path) not in MANAGER_ROUTES:
        return False
    if "cid" in params:
        return str(params["cid"]).isdigit() and _mine(db, int(params["cid"]))
    if "nid" in params:                                       # слушать — в своих лидах, удалить у себя — только свою
        n = db.get(LeadNote, int(params["nid"])) if str(params["nid"]).isdigit() else None
        if path.endswith("/hide"):
            return bool(n and n.user_id == db.info.get("uid"))
        return bool(n and not n.hidden_at and _mine(db, n.company_id))
    return True


def _mine(db: Session, cid: int) -> bool:
    return db.scalar(select(Company.id).where(Company.id == cid)) is not None


def may_note(db: Session, user, cid: int) -> bool:
    """Заметку принимаем и если лида успели передать другому, пока телефон был без сети."""
    if _mine(db, cid):
        return True
    return any((m or {}).get("to") == user.id for m in db.scalars(
        select(Event.meta).where(Event.company_id == cid, Event.kind == "assigned")))


# ------------------------------------------------------------------ назначение

CLOSED = ["disqualified", "lost", "won", "unsubscribed", "archived", "ignored"]


def names(db: Session) -> dict[int, str]:
    return {0: OWNER.name, **dict(db.execute(select(User.id, User.name)).all())}


def assignable(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.active.is_(True)).order_by(User.name)))


def assign(db: Session, where: list, owner_id: int | None) -> int:
    """Назначает подходящих лидов сотруднику; None снимает назначение. Возвращает, сколько изменилось."""
    changed = Company.owner_id.isnot(None) if owner_id is None else or_(Company.owner_id.is_(None), Company.owner_id != owner_id)
    rows = db.execute(select(Company.id, Company.owner_id).where(*where, changed)).all()
    uid, now = db.info.get("uid"), utcnow()
    for i in range(0, len(rows), 500):
        part = rows[i:i + 500]
        db.execute(insert(Event), [{"company_id": cid, "kind": "assigned", "user_id": uid, "meta": {"from": was, "to": owner_id}} for cid, was in part])
        db.execute(update(Company).where(Company.id.in_([cid for cid, _ in part]))
                   .values(owner_id=owner_id, assigned_at=now if owner_id else None).execution_options(synchronize_session=False))
    db.commit()
    db.expire_all()
    return len(rows)


def delete_user(db: Session, user: User) -> int:
    """Удаляет сотрудника. Лиды, их статусы и переписка остаются, лиды становятся свободными."""
    n = assign(db, [Company.owner_id == user.id], None)
    for table in (Event, LeadNote, ThreadMessage):            # история остаётся без ссылки на удалённого
        db.execute(update(table).where(table.user_id == user.id).values(user_id=None))
    db.delete(user)
    db.commit()
    return n


# ------------------------------------------------------------------ статистика

PERIODS = {"7": "7 дней", "30": "30 дней", "all": "Всё время"}
WORK = ["manual_sent", "manual_reply", "status_change"]
RESULTS = {"awaiting", "ignored", "archived", "replied", "meeting", "proposal", "won", "nurture", "lost", "disqualified"}   # итог, а не просто смена очереди


def _counts(kind: str, meta: dict | None) -> bool:
    return kind != "status_change" or (meta or {}).get("to") in RESULTS


def stats(db: Session, ids: list[int], days: int | None = None) -> dict[int, dict]:
    """По каждому сотруднику. Назначено, не начато и ждут — на сейчас; остальное — сколько разных лидов за период.
    Действие засчитывается тому, кто его сделал, даже если лид потом передали другому."""
    out = {i: dict(assigned=0, fresh=0, waiting=0, processed=0, written=0, messages=0, replied=0, meetings=0,
                   won=0, rejected=0) for i in ids}
    if not ids:
        return out
    mine: dict[int, list] = {i: [] for i in ids}
    for cid, owner, status in db.execute(select(Company.id, Company.owner_id, Company.status).where(Company.owner_id.in_(ids))):
        mine[owner].append((cid, status))
    q = select(Event.user_id, Event.company_id, Event.kind, Event.meta, Event.created_at).where(
        Event.user_id.in_(ids), Event.kind.in_(WORK))
    since = utcnow() - timedelta(days=days) if days else None
    sets = {i: {k: set() for k in ("processed", "written", "replied", "meetings", "won", "rejected")} for i in ids}
    for uid, cid, kind, meta, at in db.execute(q):
        if not _counts(kind, meta):
            continue
        if since and at < since:
            continue
        s, to = sets[uid], (meta or {}).get("to")
        s["processed"].add(cid)
        if kind == "manual_sent" or to == "awaiting":
            s["written"].add(cid)
        if kind == "manual_sent":
            out[uid]["messages"] += 1
        if kind == "manual_reply" or to == "replied":
            s["replied"].add(cid)
        for status, key in (("meeting", "meetings"), ("won", "won"), ("lost", "rejected"), ("disqualified", "rejected")):
            if to == status:
                s[key].add(cid)
    for i in ids:
        out[i].update({k: len(v) for k, v in sets[i].items()})
        out[i]["assigned"] = len(mine[i])
        out[i]["waiting"] = sum(st in ("awaiting", "contacted") for _, st in mine[i])
        out[i]["fresh"] = sum(st in NOT_STARTED for _, st in mine[i])
    return out


def sent_counts(db: Session, uid: int | None = None) -> dict:
    """Сколько отправлено сегодня, с начала месяца и всего: {сотрудник: [день, месяц, всего]}. Сутки — по Стамбулу.
    uid — только его отправки. Без uid — все сотрудники, но без старых лидов до кампаний."""
    now = datetime.now(ZONE)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day, month = (d.astimezone(timezone.utc).replace(tzinfo=None) for d in (day, day.replace(day=1)))
    q = select(Event.user_id, func.sum(case((Event.created_at >= day, 1), else_=0)),
               func.sum(case((Event.created_at >= month, 1), else_=0)), func.count()).where(Event.kind == "manual_sent")
    if uid is None:
        q = q.join(Company, Company.id == Event.company_id).where(Company.campaign.isnot(None))
    else:
        q = q.where(Event.user_id == uid)
    return {u: [int(a or 0), int(b or 0), n] for u, a, b, n in db.execute(q.group_by(Event.user_id))}


EVENT_LABELS = {"manual_sent": "отправил сообщение", "manual_reply": "записал ответ клиента", "status_change": "сменил статус"}


def activity(db: Session, uid: int, limit: int = 30) -> list[dict]:
    rows = db.execute(select(Event, Company.name, Company.domain).join(Company, Company.id == Event.company_id)
                      .where(Event.user_id == uid, Event.kind.in_(WORK)).order_by(Event.created_at.desc(), Event.id.desc())
                      .limit(limit * 3)).all()
    out = []
    for e, name, domain in [r for r in rows if _counts(r[0].kind, r[0].meta)][:limit]:
        what = EVENT_LABELS[e.kind]
        if e.kind == "status_change":
            what += f": «{STATUS_LABELS.get((e.meta or {}).get('to'), '—')}»"
        out.append({"at": e.created_at, "cid": e.company_id, "name": name or domain, "what": what})
    return out
