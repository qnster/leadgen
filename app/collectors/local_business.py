"""Малый и средний бизнес с сайтом: OpenStreetMap (бесплатно, без ключа) и, опционально,
Google Places (бесплатный лимит, нужен ключ GOOGLE_PLACES_API_KEY)."""
import time

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Social
from ..utils import domain_from_url
from .common import load_seed, upsert_company

OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
SOCIAL_TAGS = {"contact:telegram": "telegram", "contact:whatsapp": "whatsapp", "contact:instagram": "instagram",
               "contact:facebook": "facebook", "contact:linkedin": "linkedin"}


OVERPASS_UA = "LeadgenPrototype/0.1"  # браузерный User-Agent Overpass отклоняет с 406


def _overpass(query: str, log) -> list[dict]:
    for attempt in range(3):
        for url in OVERPASS:
            try:
                r = httpx.post(url, data={"data": query}, timeout=150, headers={"User-Agent": OVERPASS_UA})
                if r.status_code == 200:
                    data = r.json()
                    remark = data.get("remark") or ""
                    if "error" in remark.lower() and not data.get("elements"):
                        log(f"Overpass {url.split('/')[2]}: {remark[:150]}")
                        continue
                    return data.get("elements", [])
                log(f"Overpass {url.split('/')[2]}: HTTP {r.status_code}"
                    + (" — сервер перегружен" if r.status_code in (429, 502, 504) else ""))
            except Exception as exc:
                log(f"Overpass {url.split('/')[2]}: {type(exc).__name__}")
        time.sleep(30)
    return []


def add_social(db: Session, company, kind: str, handle: str, url: str | None, source_url: str | None) -> None:
    handle = handle.strip().strip("/")
    if kind == "telegram":
        handle = "@" + handle.lstrip("@").split("/")[-1].split("?")[0]
    if kind == "whatsapp":
        digits = "".join(ch for ch in handle if ch.isdigit())
        if len(digits) < 8:
            return
        handle = "+" + digits
    exists = db.scalar(select(Social.id).where(Social.company_id == company.id, Social.kind == kind,
                                               Social.handle == handle))
    if not exists:
        db.add(Social(company_id=company.id, kind=kind, handle=handle, url=url, source_url=source_url))


def _plan(cfg: dict) -> list[tuple[str, int, str | None]]:
    """Что собирать: категории и квоты на город из profile/niches.json (выгодные ниши — больше).
    Старый формат seeds/local_business.json (categories + max_per_city) работает как запасной."""
    from .. import niches
    plan = niches.osm_plan()
    if plan:
        return plan
    per = max(1, cfg.get("max_per_city", 150) // max(1, len(cfg.get("categories", []))))
    return [(cat, per, niches.from_osm(cat)) for cat in cfg.get("categories", [])]


def _osm(db: Session, cfg: dict, log) -> int:
    from .common import add_signal
    added = 0
    plan = _plan(cfg)
    by_domain: dict[str, list] = {}
    for city in cfg["cities"]:
        # Город задаётся рамкой координат (надёжно) или административной границей по названию
        if city.get("bbox"):
            s, w, n_, e_ = city["bbox"]
            scope, prefix = f"({s},{w},{n_},{e_})", ""
        else:
            scope = "(area.a)"
            prefix = (f'area["name"="{city["name"]}"]["boundary"="administrative"]'
                      f'["admin_level"="{city["admin_level"]}"]->.a;')
        # Отдельный лимит на каждую категорию, иначе рестораны забивают всю выдачу
        parts = []
        for cat, cap, _ in plan:
            k, v = cat.split("=", 1)
            parts.append(f'(nwr["website"]["{k}"="{v}"]{scope};nwr["contact:website"]["{k}"="{v}"]{scope};);'
                         f'out tags center {cap};')
        q = f'[out:json][timeout:180];{prefix}{"".join(parts)}'
        elements = _overpass(q, log)
        n = 0
        for e in elements:
            tags = e.get("tags", {})
            domain = domain_from_url(tags.get("website") or tags.get("contact:website"))
            if not domain:
                continue
            company = upsert_company(db, domain, tags.get("name"), city["country"], "osm")
            if company is None:
                continue
            by_domain.setdefault(domain, []).append((company, city["name"]))
            osm_url = f"https://www.openstreetmap.org/{e['type']}/{e['id']}"
            category = next((f"{k}={tags[k]}" for k in ("amenity", "office", "craft", "shop", "leisure", "tourism",
                                                        "healthcare") if k in tags), None)
            audit = dict(company.audit or {})
            audit.setdefault("local", {"city": city["name"], "category": category,
                                       "phone": tags.get("phone") or tags.get("contact:phone"), "osm": osm_url})
            company.audit = audit
            if not company.niche:
                from .. import niches
                company.niche = niches.from_osm(category)
            for tag, kind in SOCIAL_TAGS.items():
                if tags.get(tag):
                    add_social(db, company, kind, tags[tag], None, osm_url)
            # WhatsApp пишем только тем, кто сам указал его как канал связи: обычный телефон
            # не считается (и правила UK/CA/AU, и антиспам WhatsApp смотрят именно на это).
            n += 1
        db.commit()
        added += n
        log(f"OpenStreetMap {city['name']}: компаний с сайтом {n}")
    # Один сайт у нескольких точек на карте — сеть клиник/студий: больше бюджет, сложнее задачи
    chains = 0
    for domain, items in by_domain.items():
        if len(items) < 3:
            continue
        company = items[0][0]
        audit = dict(company.audit or {})
        local = dict(audit.get("local") or {})
        local["locations"] = len(items)
        local["cities"] = sorted({c for _, c in items})
        audit["local"] = local
        company.audit = audit
        add_signal(db, company, "multi_location", f"Сеть: {len(items)} филиалов на карте",
                   {"locations": len(items), "cities": local["cities"]}, local.get("osm"), 0.4)
        chains += 1
    db.commit()
    if chains:
        log(f"OpenStreetMap: сетей с 3+ филиалами {chains}")
    return added


def _places(db: Session, cfg: dict, log) -> int:
    if not settings.google_places_key:
        return 0
    added = 0
    for city in cfg["cities"]:
        for query in cfg.get("google_places_queries", []):
            try:
                r = httpx.post("https://places.googleapis.com/v1/places:searchText", timeout=30, json={
                    "textQuery": f"{query} in {city['name']}", "pageSize": 20}, headers={
                    "X-Goog-Api-Key": settings.google_places_key,
                    "X-Goog-FieldMask": "places.displayName,places.websiteUri,places.internationalPhoneNumber,"
                                        "places.rating,places.userRatingCount,places.googleMapsUri"})
                r.raise_for_status()
            except Exception as exc:
                log(f"Google Places {query}/{city['name']}: {exc}")
                continue
            for p in r.json().get("places", []):
                domain = domain_from_url(p.get("websiteUri"))
                if not domain:
                    continue
                company = upsert_company(db, domain, (p.get("displayName") or {}).get("text"), city["country"],
                                         "places")
                if company is None:
                    continue
                audit = dict(company.audit or {})
                audit.setdefault("local", {"city": city["name"], "category": query,
                                           "phone": p.get("internationalPhoneNumber"),
                                           "rating": p.get("rating"), "reviews": p.get("userRatingCount"),
                                           "maps": p.get("googleMapsUri")})
                company.audit = audit
                added += 1
            db.commit()
    log(f"Google Places: компаний {added}")
    return added


def collect(db: Session, log) -> dict:
    cfg = load_seed("local_business.json")
    return {"osm": _osm(db, cfg, log), "places": _places(db, cfg, log)}
