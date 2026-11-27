"""Госзакупки на разработку: Find a Tender (UK), TED (ЕС), SAM.gov (США), CanadaBuys (Канада).

Все источники бесплатные; SAM.gov требует бесплатный API-ключ (SAM_API_KEY).
"""
import csv
import io
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Tender
from ..utils import parse_iso, utcnow
from .common import http_client, load_seed

ISO3 = {"FRA": "FR", "NLD": "NL", "SWE": "SE", "FIN": "FI", "IRL": "IE", "BEL": "BE", "DEU": "DE", "AUT": "AT",
        "ITA": "IT", "ESP": "ES", "POL": "PL", "DNK": "DK", "PRT": "PT", "LUX": "LU", "CZE": "CZ", "EST": "EE"}


def _relevant(cfg: dict, text: str) -> bool:
    t = text.lower()
    return not any(k in t for k in cfg["exclude_keywords"])


def _keyword_hit(cfg: dict, text: str) -> bool:
    t = text.lower()
    return any(re.search(r"\b" + re.escape(k) + r"\b", t) for k in cfg["keywords"])


def _save(db: Session, **fields) -> bool:
    if db.scalar(select(Tender.id).where(Tender.external_id == fields["external_id"])):
        return False
    db.add(Tender(**fields))
    return True


# ------------------------------------------------------------------ UK: Find a Tender (OCDS)

def _fts(db, cfg, client, log) -> int:
    since = (utcnow() - timedelta(days=settings.tender_lookback_days)).strftime("%Y-%m-%dT00:00:00")
    url = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
    params = {"updatedFrom": since, "stages": "tender", "limit": 100}
    added = pages = 0
    while url and pages < 15:
        r = client.get(url, params=params)
        r.raise_for_status()
        data = r.json()
        pages += 1
        for rel in data.get("releases", []):
            t = rel.get("tender") or {}
            codes = set()
            for cl in [t.get("classification") or {}] + [
                    c for i in (t.get("items") or []) for c in [i.get("classification") or {}] +
                    (i.get("additionalClassifications") or [])]:
                if cl.get("id"):
                    codes.add(str(cl["id"]))
            text = f"{t.get('title', '')} {t.get('description', '')}"
            cpv_hit = any(c.startswith(tuple(cfg["cpv_prefixes"])) for c in codes)
            if not (cpv_hit or _keyword_hit(cfg, text)) or not _relevant(cfg, text):
                continue
            notice_id = rel.get("id", "").split("-")[0:2]
            notice_url = f"https://www.find-tender.service.gov.uk/Notice/{'-'.join(notice_id)}" if notice_id else None
            value = (t.get("value") or {})
            if _save(db, source="fts", external_id=f"fts:{rel.get('ocid')}", title=t.get("title"),
                     description=(t.get("description") or "")[:5000], buyer=(rel.get("buyer") or {}).get("name"),
                     country="GB", value=value.get("amount"), currency=value.get("currency"),
                     deadline=parse_iso((t.get("tenderPeriod") or {}).get("endDate")),
                     published_at=parse_iso(rel.get("date")), url=notice_url, codes=sorted(codes)):
                added += 1
        url = (data.get("links") or {}).get("next")
        params = None
    db.commit()
    log(f"Find a Tender: страниц {pages}, новых тендеров {added}")
    return added


# ------------------------------------------------------------------ EU: TED API v3

def _txt(v):
    """Поля TED многоязычные: {'eng': '...'} или {'eng': ['...']} или списки."""
    if v is None:
        return None
    if isinstance(v, dict):
        v = v.get("eng") or v.get("ENG") or next(iter(v.values()), None)
    if isinstance(v, list):
        v = v[0] if v else None
    return v if isinstance(v, str) or v is None else str(v)


def _ted(db, cfg, client, log) -> int:
    since = (utcnow() - timedelta(days=settings.tender_lookback_days)).strftime("%Y%m%d")
    query = (f"(classification-cpv IN ({' '.join(cfg['cpv_ted'])})) AND (publication-date >= {since}) "
             f"AND (buyer-country IN ({' '.join(cfg['ted_countries'])}))")
    fields = ["publication-number", "notice-title", "buyer-name", "buyer-country", "publication-date",
              "deadline-receipt-tender-date-lot", "classification-cpv"]
    added = 0
    for page in range(1, 6):
        r = client.post("https://api.ted.europa.eu/v3/notices/search",
                        json={"query": query, "fields": fields, "limit": 100, "page": page})
        if r.status_code != 200:
            log(f"TED: HTTP {r.status_code} {r.text[:300]}")
            break
        notices = r.json().get("notices", [])
        for n in notices:
            pub = n.get("publication-number")
            title = _txt(n.get("notice-title")) or ""
            if not pub or not _relevant(cfg, title):
                continue
            cc3 = _txt(n.get("buyer-country"))
            if _save(db, source="ted", external_id=f"ted:{pub}", title=title, description=None,
                     buyer=_txt(n.get("buyer-name")), country=ISO3.get(cc3 or "", (cc3 or "")[:2]),
                     deadline=parse_iso(_txt(n.get("deadline-receipt-tender-date-lot"))),
                     published_at=parse_iso(_txt(n.get("publication-date"))),
                     url=f"https://ted.europa.eu/en/notice/-/detail/{pub}",
                     codes=n.get("classification-cpv") if isinstance(n.get("classification-cpv"), list) else None):
                added += 1
        if len(notices) < 100:
            break
    db.commit()
    log(f"TED: новых тендеров {added}")
    return added


# ------------------------------------------------------------------ US: SAM.gov

def _sam(db, cfg, client, log) -> int:
    if not settings.sam_api_key:
        log("SAM.gov: пропущен — нет SAM_API_KEY (бесплатно на sam.gov)")
        return 0
    added = 0
    fmt = "%m/%d/%Y"
    for naics in cfg["naics"]:
        r = client.get("https://api.sam.gov/opportunities/v2/search", params={
            "api_key": settings.sam_api_key, "postedFrom": (utcnow() - timedelta(days=settings.tender_lookback_days)).strftime(fmt),
            "postedTo": utcnow().strftime(fmt), "ncode": naics, "ptype": "o,k,p", "limit": 200})
        if r.status_code != 200:
            log(f"SAM.gov {naics}: HTTP {r.status_code} {r.text[:200]}")
            continue
        for o in r.json().get("opportunitiesData", []):
            title = o.get("title") or ""
            if not _relevant(cfg, title):
                continue
            if _save(db, source="sam", external_id=f"sam:{o.get('noticeId')}", title=title,
                     description=None, buyer=o.get("fullParentPathName"), country="US",
                     deadline=parse_iso(o.get("responseDeadLine")), published_at=parse_iso(o.get("postedDate")),
                     url=o.get("uiLink"), codes=[o.get("naicsCode")]):
                added += 1
    db.commit()
    log(f"SAM.gov: новых тендеров {added}")
    return added


# ------------------------------------------------------------------ Canada: CanadaBuys open data

def _canadabuys(db, cfg, client, log) -> int:
    r = client.get("https://canadabuys.canada.ca/opendata/pub/openTenderNotice-ouvertAvisAppelOffres.csv")
    r.raise_for_status()
    rows = csv.DictReader(io.StringIO(r.content.decode("utf-8-sig", "replace")))
    added = 0
    for row in rows:
        title = row.get("title-titre-eng") or ""
        gsin = row.get("gsin-nibs") or ""
        desc = row.get("tenderDescription-descriptionAppelOffres-eng") or ""
        it_code = any(g.strip().startswith(("D3", "D302", "D307")) for g in gsin.split(","))
        if not (it_code or _keyword_hit(cfg, f"{title} {row.get('gsinDescription-nibsDescription-eng', '')}")):
            continue
        if not _relevant(cfg, title):
            continue
        deadline = parse_iso((row.get("tenderClosingDate-appelOffresDateCloture") or "").replace(" ", "T"))
        if deadline and deadline < utcnow():
            continue
        ref = row.get("referenceNumber-numeroReference") or row.get("solicitationNumber-numeroSollicitation")
        url = next((v for k, v in row.items() if k and "url" in k.lower() and "eng" in k.lower() and v),
                   "https://canadabuys.canada.ca/en/tender-opportunities")
        if _save(db, source="canadabuys", external_id=f"cb:{ref}", title=title, description=desc[:5000],
                 buyer=row.get("contractingEntityName-nomEntitContractante-eng"), country="CA",
                 deadline=deadline,
                 published_at=parse_iso(row.get("publicationDate-datePublication")), url=url,
                 codes=[g.strip() for g in gsin.split(",") if g.strip()]):
            added += 1
    db.commit()
    log(f"CanadaBuys: новых тендеров {added}")
    return added


SOURCES = {"fts": _fts, "ted": _ted, "sam": _sam, "canadabuys": _canadabuys}


def collect(db: Session, log) -> dict:
    cfg = load_seed("tenders.json")
    stats = {}
    with http_client(timeout=60) as client:
        for name, fn in SOURCES.items():
            try:
                stats[name] = fn(db, cfg, client, log)
            except Exception as exc:
                db.rollback()
                stats[name] = f"error: {exc}"[:200]
                log(f"{name}: ошибка {type(exc).__name__}: {exc}"[:400])
    return stats
