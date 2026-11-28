"""Сигнал: компания нанимает разработчиков.

Бесплатно: публичные API job-бордов Greenhouse, Lever, Ashby.
Список компаний — seeds/job_boards.json (замените на свои целевые компании).
"""
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Company
from ..utils import parse_iso, utcnow
from .common import add_signal, http_client, load_seed, upsert_company

DEV_RE = re.compile(r"\b(engineer|developer|ios|android|react|flutter|front[- ]?end|back[- ]?end|"
                    r"full[- ]?stack|mobile|software|web|devops|qa)\b", re.I)
EXCLUDE_RE = re.compile(r"\b(sales|support|recruit|customer|account|marketing|solutions)\b", re.I)


def _greenhouse(client, token):
    r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    r.raise_for_status()
    return [{"title": j.get("title"), "url": j.get("absolute_url"),
             "posted": j.get("first_published") or j.get("updated_at"),
             "location": (j.get("location") or {}).get("name")} for j in r.json().get("jobs", [])], \
        f"https://boards.greenhouse.io/{token}"


def _lever(client, token):
    r = client.get(f"https://api.lever.co/v0/postings/{token}", params={"mode": "json"})
    r.raise_for_status()
    return [{"title": j.get("text"), "url": j.get("hostedUrl"), "posted": j.get("createdAt"),
             "location": (j.get("categories") or {}).get("location")} for j in r.json()], \
        f"https://jobs.lever.co/{token}"


def _ashby(client, token):
    r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
    r.raise_for_status()
    return [{"title": j.get("title"), "url": j.get("jobUrl"), "posted": j.get("publishedAt"),
             "location": j.get("location")} for j in r.json().get("jobs", [])], \
        f"https://jobs.ashbyhq.com/{token}"


def _smartrecruiters(client, token):
    r = client.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings", params={"limit": 100})
    r.raise_for_status()
    return [{"title": j.get("name"), "url": f"https://jobs.smartrecruiters.com/{token}/{j.get('id')}",
             "posted": j.get("releasedDate"), "location": (j.get("location") or {}).get("city")}
            for j in r.json().get("content", [])], f"https://jobs.smartrecruiters.com/{token}"


def _workable(client, token):
    r = client.get(f"https://apply.workable.com/api/v1/widget/accounts/{token}")
    r.raise_for_status()
    return [{"title": j.get("title"), "url": j.get("url") or j.get("application_url"),
             "posted": j.get("published_on") or j.get("created_at"),
             "location": ", ".join(x for x in (j.get("city"), j.get("country")) if x)}
            for j in r.json().get("jobs", [])], f"https://apply.workable.com/{token}"


def _recruitee(client, token):
    r = client.get(f"https://{token}.recruitee.com/api/offers/")
    r.raise_for_status()
    return [{"title": j.get("title"), "url": j.get("careers_url"), "posted": j.get("published_at"),
             "location": j.get("location")} for j in r.json().get("offers", [])], f"https://{token}.recruitee.com"


def _bamboohr(client, token):
    r = client.get(f"https://{token}.bamboohr.com/careers/list")
    r.raise_for_status()
    return [{"title": j.get("jobOpeningName"), "url": f"https://{token}.bamboohr.com/careers/{j.get('id')}",
             "posted": None, "location": (j.get("location") or {}).get("city")}
            for j in r.json().get("result", [])], f"https://{token}.bamboohr.com/careers"


FETCHERS = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby, "smartrecruiters": _smartrecruiters,
            "workable": _workable, "recruitee": _recruitee, "bamboohr": _bamboohr}
# Угадываем адрес борда только там, где неверный адрес честно отвечает 404; остальные — по ссылке с сайта
PROBE_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable")
# Стек White Digital: такие вакансии — прямой повод предложить outstaff
STACK_RE = re.compile(r"react native|react|node|nest|typescript|next\.?js|mobile|ios|android|full[- ]?stack", re.I)


def _slugs(company: Company) -> list[str]:
    base = company.domain.split(".")[0]
    name = re.sub(r"[^a-z0-9]", "", re.sub(r"\b(inc|llc|ltd|corp|limited|co)\b\.?", "", (company.name or "").lower()))
    out = []
    for s in (base, name, base.replace("-", ""), f"{base}hq"):
        if s and len(s) > 2 and s not in out:
            out.append(s)
    return out


def discover_ats(db: Session, log, limit: int = 40) -> int:
    """Ищем job-борды у компаний, которые уже есть в базе (из App Store, SEC и т. д.)."""
    found = 0
    # Сначала самые перспективные стартапы; у малого бизнеса с карт job-бордов почти не бывает
    candidates = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.status != "needs_domain",
                                                  Company.source.notin_(["osm", "places"]))
                            .order_by(Company.score.desc().nullslast(), Company.created_at.desc())).all()
    checked = 0
    with http_client(timeout=8) as client:
        for c in candidates:
            audit = dict(c.audit or {})
            if "ats_checked" in audit:
                continue
            if checked >= limit:
                break
            checked += 1
            audit["ats_checked"] = utcnow().isoformat(timespec="seconds")
            for slug in _slugs(c):
                for ats in PROBE_ATS:
                    fetch = FETCHERS[ats]
                    try:
                        jobs, _ = fetch(client, slug)
                    except Exception:
                        continue
                    if jobs:
                        audit["ats"] = {"ats": ats, "token": slug}
                        found += 1
                        break
                if "ats" in audit:
                    break
            c.audit = audit
        db.commit()
    log(f"Поиск job-бордов: проверено компаний {checked}, найдено бордов {found}")
    return found


def collect(db: Session, log) -> dict:
    seeds = list(load_seed("job_boards.json"))
    discover_ats(db, log)
    known = {s["token"] for s in seeds}
    for c in db.scalars(select(Company).where(Company.is_demo.is_(False))).all():
        ats = (c.audit or {}).get("ats")
        if ats and ats["token"] not in known:
            seeds.append({"name": c.name, "domain": c.domain, "country": c.country, **ats})
    stats = {"boards": 0, "signals": 0}
    with http_client() as client:
        for seed in seeds:
            res = scan_board(db, client, seed, log)
            if res is None:
                continue
            stats["boards"] += 1
            stats["signals"] += 1 if res else 0
    log(f"Вакансии: проверено бордов {stats['boards']}, новых сигналов {stats['signals']}")
    return stats


def scan_board(db: Session, client, seed: dict, log=print, company: Company | None = None) -> bool | None:
    """Читает один job-борд и ставит сигнал «нанимают разработчиков». None — борд не открылся."""
    fetch = FETCHERS.get((seed.get("ats") or "").lower())
    if not fetch:
        return None
    try:
        jobs, board_url = fetch(client, seed["token"])
    except Exception as exc:
        log(f"Вакансии {seed.get('name') or seed.get('token')}: ошибка {exc}")
        return None
    dev = [j for j in jobs if j["title"] and DEV_RE.search(j["title"]) and not EXCLUDE_RE.search(j["title"])]
    if not dev:
        return False
    ages = []
    for j in dev:
        posted = parse_iso(j["posted"])
        j["posted"] = posted.isoformat() if posted else None
        j["age_days"] = (utcnow() - posted).days if posted else None
        if j["age_days"] is not None:
            ages.append(j["age_days"])
    if company is None:
        company = upsert_company(db, seed["domain"], seed.get("name"), seed.get("country"), "jobs")
    if company is None:
        return False
    old = sum(1 for a in ages if a >= 30)
    stack = sum(1 for j in dev if STACK_RE.search(j["title"]))
    strength = min(1.0, 0.35 + 0.05 * len(dev) + (0.2 if old else 0) + (0.15 if stack else 0))
    title = f"{len(dev)} вакансий разработчиков" + (f", {stack} по нашему стеку" if stack else "") + (
        f", {old} открыты 30+ дней" if old else "")
    sig = add_signal(db, company, "hiring_devs", title,
                     {"jobs": dev[:20], "total_dev_jobs": len(dev), "open_30_plus": old, "stack_match": stack},
                     board_url, strength)
    db.commit()
    return sig is not None
