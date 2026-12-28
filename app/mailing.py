"""Email рассылка: одно письмо по списку адресов, понемногу в день.

Бесплатный Render не выпускает SMTP, поэтому письма отправляет скрипт Google внутри ящика владельца (SCRIPT ниже)."""
import logging
import math
import re
import secrets
import threading
import time
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .collectors.common import is_suppressed
from .db import SessionLocal
from .models import KV, MailTo
from .outreach import unsubscribe_url
from .utils import utcnow

log = logging.getLogger(__name__)
KEY = "mailing"
MAX_DAY = 50
TZ = ZoneInfo("Europe/Istanbul")
STATUS = {"wait": "Ждёт", "sending": "Отправляется", "sent": "Отправлено", "error": "Ошибка", "stop": "Отписался"}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
URL = re.compile(r"https://script\.google\.com/(?:a/macros/[\w.-]+|macros)/s/[\w-]+/exec")
SCRIPT = """const KEY = '%s';
function doPost(e) {
  const d = JSON.parse(e.postData.contents);
  if (d.key !== KEY) return out({ok: false, error: 'key'});
  try {
    if (d.to) GmailApp.sendEmail(d.to, d.subject, d.text, {name: d.name});
    return out({ok: true, from: Session.getEffectiveUser().getEmail()});
  } catch (err) { return out({ok: false, error: String(err)}); }
}
function out(o) { return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON); }
"""
_lock = threading.Lock()
PAUSE = 20                                   # секунд между письмами одной порции


class MailError(Exception):
    pass


def state(db: Session) -> dict:
    row = db.get(KV, KEY, populate_existing=True)
    return {"on": False, "subject": "", "text": "", "name": "Optimus", "per_day": 10, "url": "", "from": "", "key": "", "error": "",
            **((row.value if row else None) or {})}


def save(db: Session, **changes) -> dict:
    value = {**state(db), **changes}
    db.merge(KV(key=KEY, value=value))
    db.commit()
    return value


def script(db: Session) -> str:
    s = state(db)
    return SCRIPT % (s["key"] or save(db, key=secrets.token_urlsafe(24))["key"])


def _post(s: dict, **data) -> dict:
    try:
        r = httpx.post(s["url"], json={"key": s["key"], **data}, timeout=60, follow_redirects=True)
        answer = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise MailError("Скрипт Google не ответил. Проверьте доступ «Все» в настройках развёртывания") from e
    if not isinstance(answer, dict) or not answer.get("ok"):
        raise MailError(str(answer.get("error") if isinstance(answer, dict) else answer)[:200])
    return answer


def connect(db: Session, url: str) -> str:
    url = url.strip()
    if not URL.fullmatch(url):
        raise MailError("Нужна ссылка вида https://script.google.com/macros/s/…/exec")
    sender = str(_post({**state(db), "url": url}).get("from") or "")[:200]
    save(db, url=url, error="", **{"from": sender})
    return sender


def add(db: Session, raw: str) -> tuple[int, int]:
    """Адреса из любого текста. Возвращает: сколько добавлено, сколько пропущено (повторы и отписавшиеся)."""
    found = list(dict.fromkeys(x.lower().strip(".") for x in EMAIL.findall(raw)))[:5000]
    have = set()
    for i in range(0, len(found), 500):
        have |= set(db.scalars(select(MailTo.email).where(MailTo.email.in_(found[i:i + 500]))))
    fresh = [x for x in found if x not in have and len(x) <= 254 and not is_suppressed(db, x)]
    db.add_all([MailTo(email=x) for x in fresh])
    db.commit()
    return len(fresh), len(found) - len(fresh)


def letter(s: dict, to: str) -> dict:
    return {"to": to, "subject": s["subject"], "name": s["name"],
            "text": f"{s['text']}\n\n--\nBu tür e-postaları almak istemiyorsanız / Unsubscribe:\n{unsubscribe_url(to)}"}


def _now():
    return utcnow().replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)


def work_time() -> bool:
    n = _now()
    return n.weekday() < 5 and 9 <= n.hour < 18


def sent_today(db: Session) -> int:
    day = _now().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    return db.scalar(select(func.count(MailTo.id)).where(MailTo.sent_at >= day)) or 0


def counts(db: Session) -> dict:
    return dict(db.execute(select(MailTo.status, func.count()).group_by(MailTo.status)).all())


def tick() -> int:
    """Одна порция. Её запускают кнопка «Запустить» и внешнее расписание, поэтому между порциями держим паузу сами."""
    if not _lock.acquire(blocking=False):
        return 0
    done = 0
    try:
        with SessionLocal() as db:
            s = state(db)
            last = db.scalar(select(func.max(MailTo.sent_at)))
            if not (s["on"] and s["url"] and work_time()) or (last and last > utcnow() - timedelta(minutes=45)):
                return 0
            for i in range(min(math.ceil(s["per_day"] / 6), s["per_day"] - sent_today(db))):
                if i:
                    time.sleep(PAUSE)
                    s = state(db)                                    # за это время могли нажать «Пауза»
                if not s["on"]:
                    break
                row = _next(db)
                if not row:
                    save(db, on=False)
                    break
                # Отметка до отправки: если связь оборвётся, второе письмо тому же человеку не уйдёт
                if not db.execute(update(MailTo).where(MailTo.id == row.id, MailTo.status == "wait").values(status="sending", sent_at=utcnow())).rowcount:
                    db.rollback()
                    continue
                db.commit()
                try:
                    _post(s, **letter(s, row.email))
                except MailError as e:
                    row.status, row.error = "error", str(e)
                    save(db, on=False, error=str(e))
                    break
                row.status = "sent"
                db.commit()
                done += 1
    except Exception:
        log.exception("mailing")
    finally:
        _lock.release()
    return done


def _next(db: Session) -> MailTo | None:
    while row := db.scalar(select(MailTo).where(MailTo.status == "wait").order_by(MailTo.id).limit(1)):
        if not is_suppressed(db, row.email):
            return row
        row.status = "stop"
        db.commit()
    return None


def tick_later() -> None:
    threading.Thread(target=tick, daemon=True).start()
