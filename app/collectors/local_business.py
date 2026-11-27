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


def _osm(db: Session, cfg: dict, log) -> int:
    added = 0
    for city in cfg["cities"]:
        parts = []
        for cat in cfg["categories"]:
            k, v = cat.split("=", 1)
            parts.append(f'nwr(area.a)["website"]["{k}"="{v}"];')
            parts.append(f'nwr(area.a)["contact:website"]["{k}"="{v}"];')
        q = (f'[out:json][timeout:120];area["name"="{city["name"]}"]["boundary"="administrative"]'
             f'["admin_level"="{city["admin_level"]}"]->.a;({"".join(parts)});out tags center {cfg["max_per_city"]};')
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
            osm_url = f"https://www.openstreetmap.org/{e['type']}/{e['id']}"
            audit = dict(company.audit or {})
            audit.setdefault("local", {"city": city["name"],
                                       "category": next((f"{k}={tags[k]}" for k in ("amenity", "office", "craft",
                                                                                     "shop", "leisure", "tourism")
                                                         if k in tags), None),
                                       "phone": tags.get("phone") or tags.get("contact:phone"), "osm": osm_url})
            company.audit = audit
            for tag, kind in SOCIAL_TAGS.items():
                if tags.get(tag):
                    add_social(db, company, kind, tags[tag], None, osm_url)
            # Вне США малый бизнес часто отвечает в WhatsApp на основной номер. Номер не проверен —
            # отправка всё равно ручная: если WhatsApp на номере нет, wa.me просто не откроет чат.
            phone = tags.get("contact:mobile") or tags.get("mobile") or tags.get("phone") or tags.get("contact:phone")
            if (phone and phone.strip().startswith("+") and city["country"] != "US"
                    and not tags.get("contact:whatsapp")):
                add_social(db, company, "whatsapp", phone.split(";")[0], None, osm_url + "#phone")
            n += 1
        db.commit()
        added += n
        log(f"OpenStreetMap {city['name']}: компаний с сайтом {n}")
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
