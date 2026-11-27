"""Сигнал: компания привлекла инвестиции (США, SEC Form D через EDGAR — бесплатно).

Form D подают компании, которые продают акции/доли по исключению Reg D: в основном
стартапы и частные компании. Берём только новые подачи (не поправки) от компаний
моложе 5 лет. В Form D нет сайта — домен ищем по названию и проверяем сам сайт.
"""
import re
import time
import xml.etree.ElementTree as ET
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Company, Signal
from ..utils import parse_iso, utcnow
from .common import add_signal, http_client, upsert_company

EXCLUDED_INDUSTRIES = {
    "pooled investment fund", "reits and finance", "residential", "commercial", "other real estate",
    "construction", "commercial banking", "insurance", "investing", "investment banking",
    "other banking and financial services", "oil and gas", "coal mining", "electric utilities",
    "other energy", "agriculture", "biotechnology", "pharmaceuticals", "lodging and conventions",
}
SUFFIX_RE = re.compile(r"\b(inc|incorporated|llc|l\.l\.c|corp|corporation|co|company|ltd|limited|lp|llp|pbc|"
                       r"holdings?|group|the)\b\.?", re.I)
INDUSTRY_WORDS = {"technologies", "technology", "tech", "labs", "lab", "ai", "software", "systems", "solutions",
                  "health", "therapeutics", "bio", "platform", "platforms", "digital", "global", "ventures", "studios",
                  "studio", "networks", "network", "data", "analytics", "robotics", "energy", "capital", "partners"}
MIN_SOLD = 100_000
MAX_FILINGS = 300
MAX_CANDIDATES = 60


def _sec_client() -> httpx.Client:
    return httpx.Client(timeout=30, follow_redirects=True,
                        headers={"User-Agent": settings.sec_user_agent, "Accept-Encoding": "gzip, deflate"})


def _search(client, start: str, end: str) -> list[dict]:
    out = []
    for offset in range(0, MAX_FILINGS, 100):
        r = client.get("https://efts.sec.gov/LATEST/search-index",
                       params={"forms": "D", "dateRange": "custom", "startdt": start, "enddt": end, "from": offset})
        r.raise_for_status()
        hits = r.json().get("hits", {}).get("hits", [])
        out += [h["_source"] for h in hits if h["_source"].get("file_type") == "D"]
        if len(hits) < 100:
            break
        time.sleep(0.2)
    return out


def _parse(xml_text: str) -> dict | None:
    root = ET.fromstring(xml_text)

    def f(path):
        return (root.findtext(path) or "").strip()

    def num(path):
        try:
            return float(f(path))
        except ValueError:
            return None

    people = []
    for p in root.findall(".//relatedPersonInfo"):
        name = f"{p.findtext('.//firstName') or ''} {p.findtext('.//lastName') or ''}".strip()
        roles = [r.text for r in p.findall(".//relationship") if r.text]
        people.append({"name": name, "roles": roles,
                       "title": (p.findtext(".//relationshipClarification") or "").strip()})
    return {
        "name": f(".//primaryIssuer/entityName"),
        "city": f(".//primaryIssuer/issuerAddress/city").title(),
        "state": f(".//primaryIssuer/issuerAddress/stateOrCountry"),
        "phone": f(".//primaryIssuer/issuerPhoneNumber"),
        "young": f(".//yearOfInc/withinFiveYears") == "true",
        "year": f(".//yearOfInc/value"),
        "industry": f(".//industryGroupType"),
        "revenue": f(".//issuerSize/revenueRange"),
        "amendment": f(".//isAmendment") == "true",
        "first_sale": f(".//dateOfFirstSale/value"),
        "offering": num(".//totalOfferingAmount"),
        "sold": num(".//totalAmountSold"),
        "investors": num(".//totalNumberAlreadyInvested"),
        "people": people[:6],
    }


def _core(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", SUFFIX_RE.sub("", name.lower()))


def find_domain(name: str) -> tuple[str | None, str | None]:
    """Перебираем очевидные домены и подтверждаем по названию на самом сайте."""
    core = _core(name)
    if len(core) < 3:
        return None, None
    # Варианты названия: целиком, без отраслевых слов («Technologies», «Labs», «AI»…), первое слово
    words = [w for w in re.split(r"[^a-z0-9]+", SUFFIX_RE.sub("", name.lower())) if w]
    trimmed = [w for w in words if w not in INDUSTRY_WORDS]
    variants = []
    for v in (core, "".join(trimmed), "-".join(trimmed), words[0] if len(words) > 1 and len(words[0]) >= 5 else ""):
        if v and len(v) >= 3 and v not in variants:
            variants.append(v)
    candidates = []
    for v in variants:
        candidates += [f"{v}.com", f"{v}.io", f"{v}.ai", f"{v}.co", f"get{v}.com", f"try{v}.com", f"{v}hq.com",
                       f"{v}app.com", f"{v}.app", f"{v}.health", f"{v}labs.com", f"use{v}.com"]
    candidates = list(dict.fromkeys(candidates))[:30]
    check = re.sub(r"[^a-z0-9]", "", "".join(trimmed)) or core
    from concurrent.futures import ThreadPoolExecutor

    def probe(d):
        try:
            r = c.get(f"https://{d}")
        except Exception:
            return None
        if r.status_code >= 400 or "html" not in r.headers.get("content-type", ""):
            return None
        page = re.sub(r"[^a-z0-9]", "", r.text[:20000].lower())
        if any(p in page for p in ("parked", "domainforsale", "buythisdomain", "thisdomainmaybeforsale")):
            return None
        if core in page or (len(check) >= 4 and check in page):
            return (r.url.host or "").removeprefix("www.") or d, str(r.url)
        return None

    with http_client(timeout=6) as c, ThreadPoolExecutor(8) as pool:
        for res in pool.map(probe, candidates):  # порядок кандидатов сохраняется
            if res:
                return res
    return None, None


def collect(db: Session, log) -> dict:
    end = utcnow().date()
    start = end - timedelta(days=settings.funding_lookback_days)
    stats = {"filings": 0, "matched": 0, "with_domain": 0, "needs_domain": 0}
    with _sec_client() as client:
        try:
            filings = _search(client, start.isoformat(), end.isoformat())
        except Exception as exc:
            log(f"SEC: поиск не удался: {exc}")
            return stats
        stats["filings"] = len(filings)
        for f in filings:
            if stats["matched"] >= MAX_CANDIDATES:
                break
            cik = f["ciks"][0].lstrip("0")
            adsh = f["adsh"]
            evidence = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/"
            if db.scalar(select(Signal.id).where(Signal.evidence_url == evidence)):
                continue
            time.sleep(0.15)  # SEC: не больше 10 запросов в секунду
            try:
                r = client.get(evidence + "primary_doc.xml")
                r.raise_for_status()
                d = _parse(r.text)
            except Exception:
                continue
            if (not d or d["amendment"] or not d["young"] or d["industry"].lower() in EXCLUDED_INDUSTRIES
                    or (d["sold"] or 0) < MIN_SOLD or d["state"] in ("", None)):
                continue
            stats["matched"] += 1
            domain, url = find_domain(d["name"])
            if domain:
                company = upsert_company(db, domain, d["name"], "US", "sec_form_d")
                stats["with_domain"] += 1
            else:
                company = upsert_company(db, f"cik{cik}.unresolved", d["name"], "US", "sec_form_d")
                if company is not None and company.status == "new":
                    company.status = "needs_domain"
                stats["needs_domain"] += 1
            if company is None:
                continue
            amount = d["sold"] or d["offering"] or 0
            money = f"{amount:,.0f}".replace(",", " ")
            title = f"Привлекли ${money} (Form D, {d['industry'] or 'отрасль не указана'})"
            add_signal(db, company, "funding_round", title, {**d, "cik": cik, "site_checked": url}, evidence,
                       0.75 if amount >= 1_000_000 else 0.6, detected_at=parse_iso(f.get("file_date")))
            db.commit()
    log(f"SEC Form D: подач {stats['filings']}, подходят {stats['matched']}, "
        f"домен найден {stats['with_domain']}, нужен домен вручную {stats['needs_domain']}")
    return stats


def unresolved_count(db: Session) -> int:
    return db.query(Company).filter(Company.status == "needs_domain").count()
