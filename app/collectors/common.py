import json

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import BASE_DIR
from ..models import Company, Signal, Suppression
from ..utils import utcnow

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")


def http_client(timeout: float = 15) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=True,
                        headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
                                 "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"})


def load_seed(name: str):
    with open(BASE_DIR / "seeds" / name, encoding="utf-8") as f:
        return json.load(f)


def is_suppressed(db: Session, email_or_domain: str) -> bool:
    value = email_or_domain.lower()
    candidates = {value}
    if "@" in value:
        candidates.add("@" + value.split("@", 1)[1])
    else:
        candidates.add("@" + value)
    return db.scalar(select(Suppression.id).where(Suppression.value.in_(candidates))) is not None


def upsert_company(db: Session, domain: str, name: str | None, country: str | None, source: str) -> Company | None:
    if is_suppressed(db, domain):
        return None
    company = db.scalar(select(Company).where(Company.domain == domain).execution_options(include_archived=True))
    if company is not None and company.archived_at:
        if source not in ("manual", "inbound"):
            return None                 # старый лид из архива сборщики не возвращают
        company.archived_at = None      # добавили вручную или сам оставил заявку
    if company is None:
        company = Company(domain=domain, name=name or domain, country=(country or None), source=source)
        db.add(company)
        db.flush()
    else:
        if not company.country and country:
            company.country = country
        if (not company.name or company.name == company.domain) and name:
            company.name = name
    return company


def add_signal(db: Session, company: Company, type_: str, title: str, detail: dict | None,
               evidence_url: str | None, strength: float, detected_at=None) -> Signal | None:
    """Без дублей: один сигнал на (компания, тип, ссылка-доказательство)."""
    existing = db.scalar(select(Signal).where(
        Signal.company_id == company.id, Signal.type == type_, Signal.evidence_url == evidence_url))
    if existing:
        existing.title, existing.detail, existing.strength = title, detail, strength
        return None
    sig = Signal(company=company, type=type_, title=title[:500], detail=detail,
                 evidence_url=evidence_url, strength=max(0.0, min(1.0, strength)),
                 detected_at=detected_at or utcnow())
    db.add(sig)
    if company.fit is None:  # предварительная оценка по сигналам, пока AI не смотрел компанию
        from ..scoring import apply
        apply(company)
    return sig
