"""ЛПР: кто в компании принимает решение и как с ним связаться.

Источники — только открытые данные: заявка SEC Form D (руководители и директора), имя владельца с сайта
компании (AI-бриф), личные LinkedIn, X, Telegram и WhatsApp со страниц её сайта (app/dm_finder.py).
Не используем каталог YC и профили Hacker News (правила YC запрещают сбор контактов пользователей),
профили GitHub (правила GitHub запрещают брать данные пользователей для незапрошенных сообщений) и LinkedIn.
"""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Company
from .utils import utcnow

RANK = [("ceo", 0), ("chief executive", 0), ("founder", 0), ("owner", 0), ("principal", 1), ("president", 1),
        ("managing", 1), ("cto", 1), ("chief technology", 1), ("coo", 2), ("product", 2), ("director", 3),
        ("partner", 3), ("executive officer", 3)]


def rank(title: str | None) -> int:
    t = (title or "").lower()
    return min((r for k, r in RANK if k in t), default=5)


def people_of(c: Company) -> list[dict]:
    """Все известные люди компании, лучший ЛПР первым."""
    out: dict[str, dict] = {}

    def add(name, title=None, linkedin=None, twitter=None, source=None):
        name = re.sub(r"\s+", " ", (name or "").strip())
        if len(name) < 3 or len(name) > 80:
            return
        key = name.lower()
        p = out.setdefault(key, {"name": name, "title": title, "linkedin": None, "twitter": None, "source": source})
        p["title"] = p["title"] or title
        p["linkedin"] = p["linkedin"] or linkedin
        p["twitter"] = p["twitter"] or twitter

    for p in (c.audit or {}).get("people") or []:
        add(p.get("name"), p.get("title"), p.get("linkedin"), p.get("twitter"), p.get("source"))
    for s in c.signals:
        for p in (s.detail or {}).get("people") or []:           # SEC Form D: руководители
            title = p.get("title") or ", ".join(p.get("roles") or [])
            add(p.get("name", "").title(), title, source="SEC Form D")
    owner = (c.brief or {}).get("owner_name")
    if owner:
        add(owner, "owner / founder", source="сайт")
    return sorted(out.values(), key=lambda p: (rank(p["title"]), not p["linkedin"]))


def best(c: Company) -> dict | None:
    ppl = people_of(c)
    return ppl[0] if ppl else None


def purge_yc(c: Company) -> bool:
    """Удаляет людей, собранных со страниц каталога YC: правила сайта YC запрещают парсинг и сбор контактов."""
    audit = dict(c.audit or {})
    ppl = audit.get("people") or []
    yc_names = {p.get("name") for p in ppl if p.get("source") == "YC"}
    if not yc_names:
        return False
    audit["people"] = [p for p in ppl if p.get("source") != "YC"]
    c.audit = audit
    brief = dict(c.brief or {})
    if brief.get("owner_name") in yc_names:
        brief.pop("owner_name", None)
        brief.pop("owner_title", None)
        c.brief = brief
    return True


def enrich_people(db: Session, log=print, limit: int = 60) -> int:
    """ЛПР из открытых данных без парсинга чужих сайтов: руководители из заявок SEC Form D, имена с сайта
    компании, автор поста на HN. Лучший ЛПР записывается в бриф. Заодно чистит данные, собранные со
    страниц YC раньше (их правила это запрещают)."""
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.campaign.is_(None),
                                            Company.status.notin_(["disqualified", "unsubscribed", "archived", "ignored", "lost"]))
                      .order_by(Company.score.desc().nullslast()).limit(3000)).all()
    purged = found = 0
    for c in rows:
        if purge_yc(c):
            purged += 1
        top = best(c)
        if top and found < limit and not (c.brief or {}).get("owner_name"):
            c.brief = {**(c.brief or {}), "owner_name": top["name"], "owner_title": top.get("title")}
            found += 1
        c.audit = {**(c.audit or {}), "people_checked": utcnow().isoformat(timespec="seconds")}
    db.commit()
    log(f"ЛПР: найдено имён {found}" + (f", удалены данные со страниц YC у {purged} компаний" if purged else ""))
    return found
