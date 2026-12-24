"""Карты как главный источник компаний для кампании «Турция» и проверка телефонов на сайтах.

С карты берём только ссылку на сайт: название, телефоны и остальное читаем на самом сайте компании.
Правила Google запрещают хранить названия, адреса и телефоны из Google Карт, поэтому они в базу не попадают.
Google Карты включаются ключом GOOGLE_PLACES_API_KEY; без него работает OpenStreetMap (бесплатно, но компаний меньше).
"""
import html as htmllib
import re

import httpx
from sqlalchemy.orm import Session

from ..config import settings
from ..models import KV
from ..utils import domain_from_url, utcnow
from .common import http_client

GOOGLE_MONTH, GOOGLE_RUN = 900, 250          # бесплатно 1 000 запросов в месяц; дальше $35 за 1 000, туда не заходим
USAGE_KEY = "google_places_usage"
QUERIES = ["uluslararası nakliyat firması", "freight forwarder", "gümrük müşavirliği", "parsiyel taşımacılık", "lojistik firması"]
# город: (юг, запад, север, восток)
CITIES = {"İstanbul": (40.80, 28.40, 41.30, 29.50), "Mersin": (36.70, 34.40, 36.95, 34.95), "İzmir": (38.25, 26.90, 38.60, 27.35),
          "Kocaeli": (40.65, 29.35, 40.90, 30.10), "Bursa": (40.10, 28.80, 40.45, 29.30), "Ankara": (39.75, 32.50, 40.10, 33.05),
          "Gaziantep": (36.95, 37.20, 37.20, 37.60), "Hatay": (36.15, 36.05, 36.75, 36.35), "Adana": (36.90, 35.15, 37.10, 35.50),
          "Tekirdağ": (40.95, 27.45, 41.35, 28.10), "Antalya": (36.80, 30.55, 37.00, 30.90), "Trabzon": (40.95, 39.60, 41.05, 39.85)}
NOT_SITE = re.compile(r"(^|\.)(facebook|instagram|linkedin|twitter|x|google|goo|wa|whatsapp|youtube|sahibinden|linktr|blogspot|wixsite)\.\w+$"
                      r"|\.gov\.tr$|\.edu\.tr$|evdene?ve|evtasima")       # госорганы и переезды квартир не наши
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]


def _member(url: str | None, city: str, source: str, phone: str | None = None) -> dict | None:
    domain = domain_from_url(url or "")
    if not domain or NOT_SITE.search(domain):
        return None
    return {"name": "", "domain": domain, "url": url, "city": city, "contact": bool(phone), "source": source, "map_phone": phone}


def osm(log) -> list[dict]:
    out, failed = [], 0
    kinds = '"office"~"^(logistics|forwarder|freight_forwarder|customs_broker|customs|moving_company|transport)$"'
    for city, box in CITIES.items():
        b = f"({','.join(map(str, box))})"
        q = (f'[out:json][timeout:25];(nwr[{kinds}]["website"]{b};nwr[{kinds}]["contact:website"]{b};'
             f'nwr["office"]["website"]["name"~"loj.st.k|logistic|g.mr.k|nakliyat|forwarding",i]{b};);out tags 400;')
        for url in OVERPASS:
            try:
                r = httpx.post(url, data={"data": q}, timeout=30, headers={"User-Agent": "LeadgenPrototype/0.1"})
                r.raise_for_status()
                rows = [_member(t.get("website") or t.get("contact:website"), city, "osm", t.get("phone") or t.get("contact:phone"))
                        for t in (e.get("tags", {}) for e in r.json().get("elements", []))]
                out += [m for m in rows if m]
                failed = 0
                break
            except Exception as exc:
                err = f"{type(exc).__name__}"
        else:
            log(f"OpenStreetMap, {city}: не ответил ({err})")
            failed += 1
            if failed == 2:                                          # карта перегружена: не ждём остальные города
                log("OpenStreetMap перегружен, остальные города пропускаем до следующего запуска")
                break
    log(f"OpenStreetMap: сайтов {len({m['domain'] for m in out})}")
    return out


def google(db: Session, log) -> list[dict]:
    """Поиск по Google Картам в пределах бесплатного лимита."""
    if not settings.google_places_key:
        log("Google Карты: нет ключа GOOGLE_PLACES_API_KEY, ищем по OpenStreetMap и списку UTİKAD")
        return []
    month = f"{utcnow():%Y-%m}"
    row = db.get(KV, USAGE_KEY)
    used = int(((row.value if row else None) or {}).get(month, 0))
    left, out, calls = min(GOOGLE_RUN, GOOGLE_MONTH - used), [], 0
    try:
        for query in QUERIES:
            for city in CITIES:
                token = None
                for _ in range(3):                                   # до 60 компаний на запрос
                    if calls >= left:
                        log("Google Карты: бесплатный лимит на сейчас исчерпан")
                        return out
                    body = {"textQuery": f"{query} {city}", "regionCode": "TR", "languageCode": "tr", "pageSize": 20}
                    calls += 1
                    r = httpx.post("https://places.googleapis.com/v1/places:searchText", timeout=30,
                                   json={**body, **({"pageToken": token} if token else {})},
                                   headers={"X-Goog-Api-Key": settings.google_places_key, "X-Goog-FieldMask":
                                            "nextPageToken,places.websiteUri,places.internationalPhoneNumber,places.businessStatus"})
                    if r.status_code != 200:                          # тело ответа может содержать ключ — не печатаем
                        log(f"Google Карты: ошибка HTTP {r.status_code}, проверьте ключ и включён ли Places API (New)")
                        return out
                    j = r.json()
                    rows = [_member(p.get("websiteUri"), city, "google_maps", p.get("internationalPhoneNumber"))
                            for p in j.get("places", []) if p.get("businessStatus") in (None, "OPERATIONAL")]
                    out += [m for m in rows if m]
                    token = j.get("nextPageToken")
                    if not token:
                        break
        return out
    finally:
        db.merge(KV(key=USAGE_KEY, value={month: used + calls}))
        db.commit()
        log(f"Google Карты: запросов {calls}, за месяц {used + calls} из {GOOGLE_MONTH}, сайтов {len({m['domain'] for m in out})}")


def members(db: Session, log) -> list[dict]:
    """Компании с карт без повторов: сначала Google, потом OpenStreetMap."""
    return list({m["domain"]: m for m in osm(log) + google(db, log)}.values())


# ---------------------------------------------------------------- телефоны

AREA = set("""212 216 222 224 226 228 232 236 242 246 248 252 256 258 262 264 266 272 274 276 282 284 286 288 312 318 322 324 326 328
332 338 342 344 346 348 352 354 356 358 362 364 366 368 370 372 374 376 378 380 382 384 386 388 412 414 416 422 424 426 428 432 434
436 438 442 446 452 454 456 458 462 464 466 472 474 476 478 482 484 486 488 850""".split())
PHONE = re.compile(r"(?<![\d.,/-])(?:\+|00)?(?:90[\s().-]*)?(?:\(?0?\)?[\s.-]*)\(?[2-58]\d{2}\)?[\s().-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}(?!\d)")
FAX = re.compile(r"(faks|fax|belgegecer|mersis|vergi|sicil)\W*(no|numara\w*)?\W*$")
BOSS = [("CEO, генеральный директор", re.compile(r"genel mudur(?! yard)|\bceo\b|general manager|managing director|yonetim kurulu baskan")),
        ("COO, операционный директор", re.compile(r"\bcoo\b|operasyon (direktor|muduru|genel mudur)|operations? (director|manager)|chief operating"))]
PARTNER = re.compile(r"is ?birlig|partner|kurumsal satis|satis (ve pazarlama|departman|muduru|ekib)|is gelistirme|business development|"
                     r"teklif (al|icin|hatt)|sales")


def normal_phone(raw: str) -> str | None:
    """Турецкий номер в виде +90XXXXXXXXXX или None, если такого номера не бывает."""
    d = re.sub(r"\D", "", raw or "")
    d = d[2:] if d.startswith("00") else d
    d = d[2:] if len(d) == 12 and d.startswith("90") else d[3:] if len(d) == 13 and d.startswith("900") else d[1:] if len(d) == 11 and d[0] == "0" else d
    return f"+90{d}" if len(d) == 10 and (d[:3] in AREA or re.match(r"5[0-5]\d", d)) and len(set(d[3:])) > 1 else None


def on_page(value: str, html: str) -> bool:
    """Есть ли номер на странице в любой записи: +90 212…, (0212) …, 444 71 70."""
    digits = re.sub(r"\D", "", value)
    digits = digits[-10:] if len(digits) >= 10 else digits
    text = re.sub(r"<[^>]+>", " ", html) + " " + " ".join(re.findall(r'(?:tel:|phone=|wa\.me/)([^"\']+)', html))
    return re.search(r"(?<!\d)(?:\+?\(?0{0,2}90\)?|0)?[\s().-]*0?" + r"[\s().\-/]*".join(digits) + r"(?!\d)", text) is not None


def phones(pages: dict[str, str], map_phone: str | None = None) -> list[dict]:
    """Номера с сайта компании: руководителя, отдела сотрудничества или продаж, общий. Факс и вакансии пропускаем."""
    from .tr_logistics import PAGES, fold
    job, today, found = PAGES[0][1], f"{utcnow():%Y-%m-%d}", {}
    for url, text in pages.items():
        if job.search(fold(url)):
            continue
        for m in PHONE.finditer(text):
            num = normal_phone(m.group(0))
            before = fold(text[max(0, m.start() - 70):m.start()])
            if not num or FAX.search(before):
                continue
            before = re.split(r"\d{2}[\s.-]?\d{2}\b", before)[-1]         # подпись до предыдущего номера к этому не относится
            boss = next((role for role, pat in BOSS if pat.search(before)), None)
            row = {"kind": "phone", "value": num, "level": "lpr" if boss else "company", "source": url, "checked": today}
            if boss or PARTNER.search(before):
                row["role"] = boss or "сотрудничество и продажи"
            old = found.get(num)
            if not old or (row.get("role") and not old.get("role")):
                found[num] = row
    if (n := normal_phone(map_phone or "")) in found:
        found[n]["on_map"] = True                                    # номер на карте и на сайте совпал
    rank = lambda x: (x["level"] != "lpr", not x.get("role"), not x.get("on_map"), x["value"].startswith("+905"))
    return sorted(found.values(), key=rank)[:4]


def verify(db: Session, companies: list, log) -> int:
    """Номера уже найденных лидов: остались ли они на странице, где мы их взяли."""
    from .. import campaigns
    from .tr_logistics import text_of
    from concurrent.futures import ThreadPoolExecutor
    today, jobs = f"{utcnow():%Y-%m-%d}", []
    for c in companies:
        for x in campaigns.data(c).get("contacts") or []:
            if x["kind"] == "phone" and str(x.get("source", "")).startswith("http") and x.get("checked") != today:
                jobs.append((c, x["value"], x["source"]))

    def one(job):
        try:
            with http_client(12) as client:
                r = client.get(job[2])
            if r.status_code >= 400:
                return None
            if on_page(job[1], htmllib.unescape(r.text[:3_000_000])):
                return True
            # нет в справочнике или в старом объявлении — ещё не значит, что номер устарел
            own = (domain_from_url(job[2]) or "") == job[0].domain
            return False if own and len(text_of(r.text[:900_000])) > 300 else None
        except Exception:
            return None                                              # сайт не ответил: ничего не утверждаем
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(one, jobs))
    for (c, value, _), ok in zip(jobs, results):
        if ok is None:
            continue
        rows = [({**x, "checked": today, "stale": not ok} if x["kind"] == "phone" and x["value"] == value else x)
                for x in campaigns.data(c)["contacts"]]
        c.audit = {**(c.audit or {}), "camp": {**campaigns.data(c), "contacts": rows}}
    db.commit()
    log(f"Телефоны: проверено {sum(r is not None for r in results)} из {len(jobs)}, на сайте больше нет {results.count(False)}")
    return results.count(True)
