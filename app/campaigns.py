"""Кампании: поиск под конкретный рынок со своими требованиями и своей силой сигналов.

Сила (0–100) = повод написать сейчас (до 50) + деньги и рост (до 35) + контакт ЛПРа (до 15).
Описание кампании, веса поводов и пороги — в profile/campaigns.json.

Данные лида кампании лежат в audit["camp"]: city, size, role, role_ru, question, question_ru, russia_office,
checks = {ads_google, ads_meta, social_active: true/false; contact: personal/named/generic/none}.
Чего нет в checks — «не проверено» и баллов не даёт.
"""
import json
from datetime import timedelta
from functools import lru_cache
from urllib.parse import quote_plus

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .config import BASE_DIR
from .models import SIGNAL_LABELS, Company, Event
from .utils import utcnow

TODO = ("linkedin_task", "manual_review")               # ждут ручной обработки
VACANCY = ("process_hire", "manual_hire", "ops_hire")
NO_DECAY = ("ens_route", "manual_site")                 # правило и вид сайта не устаревают
RELIABILITY = {"origin": 1.0, "retold": 0.8, "headline": 0.5, "undated": 0.5}
CONTACT_POINTS = {"personal": 15, "named": 8, "generic": 4, "none": 0}
CONTACT_LABELS = {"personal": "личный LinkedIn или мессенджер", "named": "имя и должность на сайте",
                  "generic": "только общий телефон или почта", "none": "не нашли"}
CHECKS = {"ads_google": ("Реклама в Google", 4), "ads_meta": ("Реклама в Facebook или Instagram", 4),
          "social_active": ("Посты в соцсетях за 30 дней", 3)}


@lru_cache
def all_campaigns() -> list[dict]:
    return json.loads((BASE_DIR / "profile" / "campaigns.json").read_text(encoding="utf-8"))


def get(cid: str | None) -> dict | None:
    return next((c for c in all_campaigns() if c["id"] == cid), None)


def data(company: Company) -> dict:
    return (company.audit or {}).get("camp") or {}


def _age(s) -> int:
    return max(0, (utcnow() - (s.detected_at or s.created_at or utcnow())).days)


def _freshness(s) -> float:
    if s.type in NO_DECAY or (s.type in VACANCY and (s.detail or {}).get("open")):
        return 1.0
    age = _age(s)
    return 1.0 if age <= 30 else 0.7 if age <= 60 else 0.4 if age <= 90 else 0.0


def _reasons(company: Company, camp: dict) -> list[tuple[float, object]]:
    """Подтверждённые поводы, сильный — первым. Не прошедшие валидатор (verified) не считаются."""
    out = []
    for s in company.signals:
        d = s.detail or {}
        if s.type in camp["reasons"] and d.get("verified"):
            v = camp["reasons"][s.type] * RELIABILITY.get(d.get("source_kind"), 0.5) * _freshness(s)
            if v > 0:
                out.append((v, s))
    return sorted(out, key=lambda x: -x[0])


def breakdown(company: Company) -> dict:
    """Из чего сложилась сила: баллы по частям и строки-объяснения."""
    camp = get(company.campaign)
    reasons = _reasons(company, camp)
    reason, lines = 0.0, []
    if reasons:
        top, s = reasons[0]
        bonus = 0
        d = s.detail or {}
        if s.type in VACANCY and (d.get("reposted") or (d.get("open") and _age(s) > 30)):
            bonus += 10
        if any(x.type != s.type for _, x in reasons[1:]):
            bonus += 10
        reason = min(100, top + bonus) / 2
        lines.append((SIGNAL_LABELS.get(s.type, s.type), round(reason)))
    growth = 0
    hired = max([int((s.detail or {}).get("count") or 0) for s in company.signals
                 if s.type == "hiring_any" and _freshness(s) > 0] or [0])
    if hired:
        pts = 12 if hired >= 6 else 8 if hired >= 3 else 4
        growth += pts
        lines.append((f"Нанимают, вакансий: {hired}", pts))
    ages = [_age(s) for s in company.signals if s.type == "investment" and (s.detail or {}).get("verified")]
    if ages and min(ages) <= 365:
        pts = 12 if min(ages) <= 183 else 6
        growth += pts
        lines.append(("Инвестиции", pts))
    checks = data(company).get("checks") or {}
    for key, (label, pts) in CHECKS.items():
        if checks.get(key):
            growth += pts
            lines.append((label, pts))
    contact = CONTACT_POINTS.get(checks.get("contact"), 0)
    if contact:
        lines.append(("Контакт ЛПРа: " + CONTACT_LABELS[checks["contact"]], contact))
    return {"reason": round(reason, 1), "growth": growth, "contact": contact,
            "total": round(reason + growth + contact, 1), "lines": lines,
            "top": reasons[0][1] if reasons else None, "others": [s for _, s in reasons[1:]]}


def apply(company: Company) -> None:
    camp, b = get(company.campaign), breakdown(company)
    company.score = b["total"]
    company.primary_signal = b["top"].type if b["top"] else None
    if b["total"] >= camp["first"] and b["top"]:
        company.tier = "A"
    else:
        company.tier = "B" if b["total"] >= camp["second"] else "C"


def _links(company: Company) -> dict:
    name = company.name or company.domain
    role = data(company).get("role") or "Genel Müdür"
    social = data(company).get("socials") or {}
    return {"linkedin": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(f"{name} {role}"),
            "ads_google": f"https://adstransparency.google.com/?region=TR&domain={quote_plus(company.domain)}",
            "ads_meta": "https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=TR"
                        f"&search_type=keyword_unordered&q={quote_plus(name)}",
            "social_active": social.get("linkedin") or social.get("instagram") or social.get("facebook")
                             or "https://www.google.com/search?q="
                             + quote_plus(f"{name} (site:linkedin.com/company OR site:instagram.com)"),
            "size": "https://www.google.com/search?q=" + quote_plus(f"{name} çalışan sayısı"),
            "court": data(company).get("court_url") or "https://www.ilan.gov.tr/ilan/tum-ilanlar",
            "sanctions": "https://www.sanctionsmap.eu/"}


def card(company: Company) -> dict:
    return {"c": company, "d": data(company), "b": breakdown(company), "links": _links(company),
            "checks": data(company).get("checks") or {}}


REPEAT_DAYS = 7


def _repeat(db: Session, mine: list) -> list[dict]:
    """Написали один раз, 7 дней тишины — пора повторить. Второй раз уже не возвращаем."""
    rows = db.execute(select(Event.company_id, func.count(), func.max(Event.created_at)).where(
        Event.kind == "awaiting", Event.company_id.in_(select(Company.id).where(*mine, Company.status == "awaiting")))
        .group_by(Event.company_id)).all()
    due = {cid: at for cid, n, at in rows if n == 1 and at <= utcnow() - timedelta(days=REPEAT_DAYS)}
    if not due:
        return []
    leads = db.scalars(select(Company).where(Company.id.in_(due)).options(selectinload(Company.signals))
                       .order_by(Company.score.desc())).all()
    return [{**card(c), "sent_at": due[c.id]} for c in leads]


def switcher(db: Session) -> list[dict]:
    """Кампании для переключателя: {id, name, n}. «none» — лиды вне кампаний, если они есть."""
    n = dict(db.execute(select(Company.campaign, func.count()).where(Company.is_demo.is_(False))
                        .group_by(Company.campaign)).all())
    out = [{"id": c["id"], "name": c["name"], "n": n.get(c["id"], 0)} for c in all_campaigns()]
    rest = sum(v for k, v in n.items() if not get(k))
    return out + ([{"id": "none", "name": "Без кампании", "n": rest}] if rest else [])


def scan_progress(db: Session, cid: str) -> dict | None:
    from .models import KV
    row = db.get(KV, f"{cid}_scan")
    if not row or not row.value:
        return None
    v = row.value
    return {"checked": len(v.get("done") or {}), "total": v.get("total") or 0, "finished": bool(v.get("finished")), "stop": v.get("stop")}


def dashboard(db: Session, only: str = "") -> list[dict]:
    """По каждой кампании: счётчики и лиды на ручную обработку, самые сильные первыми."""
    out = []
    for camp in all_campaigns():
        if only and camp["id"] != only:
            continue
        mine = [Company.campaign == camp["id"], Company.is_demo.is_(False)]
        by_status = dict(db.execute(select(Company.status, func.count()).where(*mine).group_by(Company.status)).all())
        rows = db.scalars(select(Company).where(*mine, Company.status.in_(TODO), Company.tier.in_(["A", "B"]))
                          .options(selectinload(Company.signals))
                          .order_by(Company.score.desc(), Company.id).limit(100)).all()
        cards = [card(c) for c in rows]
        no_size = [x for x in cards if not x["d"].get("size")]     # сначала уточнить размер, потом писать
        cards = [x for x in cards if x["d"].get("size")]
        watch = db.scalar(select(func.count(Company.id)).where(*mine, Company.status.in_(TODO), Company.tier == "C"))
        out.append({"camp": camp, "no_size": no_size, "scan": scan_progress(db, camp["id"]), "first": [x for x in cards if x["c"].tier == "A"],
                    "second": [x for x in cards if x["c"].tier == "B"], "total": sum(by_status.values()),
                    "repeat": _repeat(db, mine),
                    "watch": watch, "awaiting": by_status.get("awaiting", 0) + by_status.get("contacted", 0),
                    "replied": by_status.get("replied", 0), "rejected": by_status.get("disqualified", 0)})
    return out
