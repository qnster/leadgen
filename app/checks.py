"""Обязательные проверки лидов кампаний. Без AI и без токенов: открытые источники и сайт самой компании.

Что проверяем: реклама в Google (открытый центр прозрачности рекламы), рекламная метка Facebook и ссылки на соцсети
на сайте, свежесть постов в Instagram (официальный API, если задан ключ), инвестиции и банкротство в новостях (GDELT),
санкции ЕС. Страницы Facebook, Instagram и LinkedIn не открываем: их правила это запрещают.

Результат лежит в audit["camp"]["facts"] = {ключ: {v: true / false / "hint" / null, at, ...}}.
null — проверили, но узнать не удалось. Ответ человека (checks) важнее.
"""
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns
from .collectors.common import add_signal, http_client
from .config import settings
from .models import Company
from .utils import utcnow

EVERY_DAYS = 7
AUTO = ("ads_google", "ads_meta", "social_active", "investment", "court", "sanctions")
GOOGLE_ADS = "https://adstransparency.google.com/anji/_/rpc/SearchService/SearchCreatives?authuser=0"
NEWS = "https://api.gdeltproject.org/api/v2/doc/doc"
NEWS_PAUSE = 10                                             # просят не чаще раза в 5 секунд, берём с запасом
TURKEY = 2792
INVEST = re.compile(r"yatirim|satin al|invest|acqui")
COURT = re.compile(r"konkordato|iflas|bankrupt")


def _day() -> str:
    return f"{utcnow():%Y-%m-%d}"


def due(company: Company) -> bool:
    """Проверить пора, если чего-то ещё не проверяли или прошла неделя."""
    facts = campaigns.data(company).get("facts") or {}
    edge = f"{utcnow() - timedelta(days=EVERY_DAYS):%Y-%m-%d}"
    return any((facts.get(k) or {}).get("at", "") < edge for k in AUTO)


def pending(db: Session) -> list[Company]:
    rows = db.scalars(select(Company).where(Company.campaign.isnot(None), Company.status.in_(campaigns.TODO))).all()
    return [c for c in rows if due(c)]


def google_ads(domain: str) -> dict:
    with http_client(15) as client:
        r = client.post(GOOGLE_ADS, data={"f.req": json.dumps(
            {"2": 40, "3": {"8": [TURKEY], "12": {"1": domain, "2": True}}, "7": {"1": 1}})})
    r.raise_for_status()
    ads = json.loads(r.text).get("1") or []
    if not ads:
        return {"v": False}
    stamp = max(int(((a.get("7") or {}).get("1")) or 0) for a in ads)
    last = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
    return {"v": last > utcnow() - timedelta(days=30), "last": f"{last:%Y-%m-%d}", "n": len(ads)}


def instagram_last(url: str) -> str | None:
    """Дата последнего поста через официальный Instagram API (business discovery)."""
    name = re.search(r"instagram\.com/([\w.]+)", url)
    if not (settings.ig_user_id and settings.ig_token and name):
        return None
    with http_client(15) as client:
        r = client.get(f"https://graph.facebook.com/v23.0/{settings.ig_user_id}",
                       params={"fields": f"business_discovery.username({name[1]}){{media.limit(3){{timestamp}}}}"},
                       headers={"Authorization": f"Bearer {settings.ig_token}"})
    r.raise_for_status()
    rows = (r.json().get("business_discovery") or {}).get("media", {}).get("data") or []
    return max((x["timestamp"][:10] for x in rows), default=None)


def site(domain: str, camp: dict) -> dict:
    """Рекламная метка и соцсети с сайта компании."""
    from .collectors.tr_logistics import fetch_site
    member = {"url": f"https://{domain}", "domain": domain, "name": domain}
    pages, socials, _ = fetch_site(member)
    known = {**socials, **(camp.get("socials") or {})}
    out = {"socials": known, "ads_meta": {"v": None}, "social_active": {"v": None}}
    if "meta" in (member.get("ads_tags") or []):
        out["ads_meta"] = {"v": "hint"}
    elif pages and not (known.get("facebook") or known.get("instagram")):
        out["ads_meta"] = {"v": False, "none": True}
    if pages and not known:
        out["social_active"] = {"v": False, "none": True}
    elif known.get("instagram"):
        try:
            last = instagram_last(known["instagram"])
            if last:
                out["social_active"] = {"v": last >= f"{utcnow() - timedelta(days=30):%Y-%m-%d}", "last": last}
        except Exception:
            pass
    return out


def short_name(name: str) -> str:
    return " ".join(re.sub(r"[^\w\s-]", " ", name).split()[:2])


def news(name: str) -> dict:
    """Инвестиции и банкротство: заголовки новостей за год, где компания названа по имени."""
    from .collectors.tr_logistics import fold
    phrase = short_name(name)
    with http_client(40) as client:
        for attempt in range(3):
            time.sleep(NEWS_PAUSE * (attempt + 1))
            try:
                r = client.get(NEWS, params={"query": f'"{phrase}"', "mode": "artlist", "format": "json",
                                             "timespan": "12months", "maxrecords": 75, "sort": "datedesc"})
            except httpx.TimeoutException:
                continue
            if r.status_code == 200 and r.text.lstrip().startswith("{"):
                break
        else:
            raise RuntimeError("новости не ответили")
    out = {"investment": {"v": False}, "court": {"v": False}}
    for a in json.loads(r.text, strict=False).get("articles") or []:
        title = fold(a.get("title"))
        if fold(phrase) not in title:
            continue
        for key, pat in (("investment", INVEST), ("court", COURT)):
            if pat.search(title) and not out[key]["v"]:
                d = str(a.get("seendate") or "")
                out[key] = {"v": True, "url": a.get("url"), "title": str(a["title"])[:200],
                            "last": f"{d[:4]}-{d[4:6]}-{d[6:8]}"}
    return out


def run(db: Session, log=print, companies: list[Company] | None = None) -> dict:
    todo = pending(db) if companies is None else companies
    if not todo:
        return {"checked": 0}
    jobs = [(c.id, c.domain, c.name or c.domain, dict(campaigns.data(c))) for c in todo]

    def quick(job):
        _, domain, _, camp = job
        out, errors = {}, []
        try:
            out.update(site(domain, camp))
        except Exception as exc:
            errors.append(f"сайт {type(exc).__name__}")
        return out, errors
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(quick, jobs))
    listed = sanctioned(db, todo, log)
    failed, closed = 0, set()                               # closed: источник попросил подождать, до следующего раза не трогаем
    for (cid, domain, name, _), (out, errors) in zip(jobs, results):
        for key, fn in (("новости", lambda: news(name)), ("Google", lambda: {"ads_google": google_ads(domain)})):
            if key in closed:
                errors.append(key)
                continue
            try:                                             # по одному и с паузами: news() ждёт сама
                out.update(fn())
            except Exception as exc:
                errors.append(f"{key} {type(exc).__name__}")
                if getattr(getattr(exc, "response", None), "status_code", 0) in (403, 429) or key == "новости":
                    closed.add(key)
        if listed is not None:
            out["sanctions"] = {"v": cid in listed}
        c = db.get(Company, cid, populate_existing=True)       # пока проверяли, карточку могли изменить
        if c is None:
            continue
        camp = dict(campaigns.data(c))
        facts = dict(camp.get("facts") or {})
        for key in AUTO:
            if key in out:
                facts[key] = {**out[key], "at": _day()}
            elif key not in facts:                           # источник не ответил: в следующий раз попробуем снова
                facts[key] = {"v": None, "at": ""}
        camp["facts"] = facts
        if out.get("socials"):
            camp["socials"] = out["socials"]
        if facts["court"].get("url"):
            camp["court_url"] = facts["court"]["url"]
        c.audit = {**(c.audit or {}), "camp": camp}
        inv = out.get("investment") or {}
        if inv.get("v"):
            add_signal(db, c, "investment", campaigns.SIGNAL_LABELS["investment"],
                       {"verified": True, "source_kind": "headline", "quote": inv["title"]}, inv["url"], 0.5,
                       datetime.strptime(inv["last"], "%Y-%m-%d"))
            db.flush()
            db.refresh(c, ["signals"])
        campaigns.apply(c)
        db.commit()
        if errors:
            failed += 1
            log(f"{domain}: не ответили — {', '.join(errors)}")
    log(f"Проверено лидов: {len(jobs)}, с пропусками: {failed}. Токены не тратились.")
    return {"checked": len(jobs), "partial": failed}


def sanctioned(db: Session, companies: list[Company], log) -> set | None:
    from .collectors.tr_logistics import check_sanctions
    if not check_sanctions(db, companies, log):
        return None
    return {c.id for c in companies if "санкцион" in str(campaigns.data(c).get("reject") or "")}
