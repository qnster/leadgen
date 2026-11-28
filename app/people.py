"""ЛПР: кто в компании принимает решение и как с ним связаться.

Источники (все бесплатные): страница компании в каталоге YC (основатели с LinkedIn и X), заявка SEC Form D
(руководители и директора), имя владельца с сайта (AI-бриф), личные LinkedIn-профили со страниц сайта,
автор поста на Hacker News.
"""
import html as htmllib
import json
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


def yc_founders(client, url: str) -> list[dict]:
    """Основатели со страницы компании в каталоге YC: имя, должность, LinkedIn, X."""
    r = client.get(url)
    if r.status_code != 200:
        return []
    text = htmllib.unescape(r.text)
    i = text.find('"founders":[')
    if i < 0:
        return []
    try:
        arr, _ = json.JSONDecoder().raw_decode(text[i + len('"founders":'):])
    except ValueError:
        return []
    return [{"name": f.get("full_name"), "title": f.get("title") or "Founder",
             "linkedin": (f.get("linkedin_url") or None), "twitter": (f.get("twitter_url") or None), "source": "YC"}
            for f in arr if f.get("full_name")]


def enrich_people(db: Session, log=print, limit: int = 60) -> int:
    """Находит основателей у стартапов YC (по странице каталога) и записывает лучшего ЛПР в бриф."""
    from .collectors.common import http_client
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.source.in_(["yc", "hn", "news", "sec_form_d",
                                                                                           "jobs", "remote_jobs"]),
                                            Company.status.notin_(["disqualified", "unsubscribed", "lost"]))
                      .order_by(Company.score.desc().nullslast()).limit(1500)).all()
    # сначала те, у кого есть страница YC (там основатели), затем остальные — по баллу
    todo = [c for c in rows if "people_checked" not in (c.audit or {})]
    todo.sort(key=lambda c: (not any(s.type == "yc_startup" for s in c.signals), -(c.score or 0)))
    todo = todo[:limit]
    found = 0
    with http_client(timeout=15) as client:
        for c in todo:
            audit = dict(c.audit or {})
            people = list(audit.get("people") or [])
            yc = next((s.evidence_url for s in c.signals if s.type == "yc_startup" and s.evidence_url), None)
            if yc:
                try:
                    people += yc_founders(client, yc)
                except Exception:
                    pass
            audit["people"] = people
            audit["people_checked"] = utcnow().isoformat(timespec="seconds")
            c.audit = audit
            top = best(c)
            if top and not (c.brief or {}).get("owner_name"):
                c.brief = {**(c.brief or {}), "owner_name": top["name"], "owner_title": top.get("title")}
                found += 1
            db.commit()
    log(f"ЛПР: проверено компаний {len(todo)}, найдено имён {found}")
    return found
