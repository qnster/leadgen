"""ОТКЛЮЧЕНО 28.11.2026: правила YC запрещают парсинг и коммерческое использование данных каталога,
в том числе через копии вроде yc-oss. Модуль оставлен для истории; collect() ничего не делает.

Стартапы Y Combinator, которые сейчас нанимают (бесплатное зеркало каталога yc-oss, без ключа).

Фильтр: активные, до 50 человек, батчи с 2022 года, рынки США / UK / Канада / Австралия / ЕС.
Сам по себе это слабый сигнал (фаундеры YC часто технические) — дальше поиск job-бордов
и анализ сайта решают, стоит ли писать.
"""
import re

from sqlalchemy.orm import Session

from .. import niches
from ..utils import domain_from_url
from .common import add_signal, http_client, upsert_company

URL = "https://yc-oss.github.io/api/companies/hiring.json"
REGION_COUNTRY = {"United States of America": "US", "America / Canada": "US", "United Kingdom": "GB",
                  "Canada": "CA", "Australia": "AU", "Netherlands": "NL", "France": "FR", "Sweden": "SE",
                  "Finland": "FI", "Germany": "DE"}
MAX_TEAM = 50
MIN_YEAR = 2022


def _year(batch: str) -> int:
    m = re.search(r"(\d{4})", batch or "")
    return int(m.group(1)) if m else 0


def collect(db: Session, log) -> dict:
    log("YC: источник отключён (правила YC запрещают коммерческое использование данных каталога)")
    return {"disabled": True}


def _collect_disabled(db: Session, log) -> dict:
    with http_client(timeout=60) as client:
        items = client.get(URL).json()
    stats = {"seen": len(items), "added": 0, "skipped": 0}
    for it in items:
        if (it.get("status") or "").lower() != "active" or not it.get("isHiring"):
            continue
        if not it.get("team_size") or it["team_size"] > MAX_TEAM or _year(it.get("batch")) < MIN_YEAR:
            continue
        country = next((REGION_COUNTRY[r] for r in it.get("regions") or [] if r in REGION_COUNTRY), None)
        if not country:
            continue
        domain = domain_from_url(it.get("website"))
        if not domain:
            continue
        detail = {"batch": it.get("batch"), "team_size": it.get("team_size"), "industry": it.get("industry"),
                  "subindustry": it.get("subindustry"), "tags": (it.get("tags") or [])[:12],
                  "one_liner": it.get("one_liner"), "locations": it.get("all_locations")}
        niche = niches.from_yc(detail)
        # Игры/крипто и т. п. не берём; инфраструктура и dev-tools почти всегда строят сами — берём только маленькие
        if niche == "excluded" or (niche == "deep_tech" and it["team_size"] > 10):
            stats["skipped"] += 1
            continue
        company = upsert_company(db, domain, it.get("name"), country, "yc")
        if company is None:
            continue
        if not company.niche:
            company.niche = niche
        # Маленькая команда без инженерного штата чаще нуждается во внешней разработке
        strength = 0.45 if it["team_size"] <= 10 else 0.35
        sig = add_signal(db, company, "yc_startup",
                         f"YC {it.get('batch')}, {it['team_size']} чел., нанимают: {it.get('one_liner') or ''}"[:300],
                         detail, it.get("url"), strength)
        stats["added"] += 1 if sig else 0
    db.commit()
    log(f"YC: просмотрено {stats['seen']}, новых стартапов {stats['added']}, "
        f"пропущено (игры, dev-tools, инфраструктура) {stats['skipped']}")
    return stats
