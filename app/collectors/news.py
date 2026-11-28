"""Сигнал: инвестраунды вне США — из новостных лент о стартапах (RSS, бесплатно).

SEC Form D покрывает только США. Здесь — Европа, UK, Канада и Австралия: AI извлекает из заголовков
компанию, сумму и раунд, сайт находим по названию. Раунд = деньги на разработку и найм в ближайшие месяцы.
"""
import re
import xml.etree.ElementTree as ET
from datetime import timedelta
from email.utils import parsedate_to_datetime

from sqlalchemy.orm import Session

from .. import ai, niches
from ..config import settings
from ..models import KV
from ..utils import domain_from_url, utcnow
from .common import add_signal, http_client, upsert_company

FEEDS = [
    ("EU-Startups", "https://www.eu-startups.com/feed/", None),
    ("Tech.eu", "https://tech.eu/feed/", None),
    ("UKTN", "https://www.uktech.news/feed", "GB"),
    ("BetaKit", "https://betakit.com/feed/", "CA"),
    ("Startup Daily", "https://www.startupdaily.net/feed/", "AU"),
    ("TechCrunch Venture", "https://techcrunch.com/category/venture/feed/", None),
]
FUNDING_RE = re.compile(r"\b(raise[sd]?|raising|secures?|secured|lands?|closes?|closed|bags?|nets?|snags?|funding|"
                        r"seed|pre-seed|series [a-c]|investment|backed)\b", re.I)
AMOUNT_RE = re.compile(r"[$€£]\s?\d|\d+(?:\.\d+)?\s?(?:m|million|k)\b", re.I)
SEEN_KEY = "news_seen"
ROUND_STRENGTH = {"pre-seed": 0.6, "seed": 0.6, "series a": 0.65, "series b": 0.5}

EXTRACT_SYSTEM = (
    "You extract startup funding announcements from news headlines. Use only the text given. "
    "Answer with a single JSON object and nothing else."
)


def _items(client, name: str, url: str, since) -> list[dict]:
    try:
        root = ET.fromstring(client.get(url).content)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        try:
            published = parsedate_to_datetime(it.findtext("pubDate") or "").replace(tzinfo=None)
        except Exception:
            published = None
        if published and published < since:
            continue
        if not (FUNDING_RE.search(title) and AMOUNT_RE.search(title)):
            continue
        desc = re.sub(r"<[^>]+>", " ", it.findtext("description") or "")
        out.append({"feed": name, "title": title, "link": link, "text": re.sub(r"\s+", " ", desc)[:400],
                    "published": published.isoformat() if published else None})
    return out


def _extract(batch: list[dict]) -> list[dict]:
    lines = "\n".join(f'{i}. {b["title"]} — {b["text"][:250]}' for i, b in enumerate(batch))
    prompt = f"""Headlines:
{lines}

For each headline that announces a specific company raising money, return an object. Skip roundups, funds raising
money, acquisitions and IPOs.
Return JSON: {{"items": [{{"i": headline number, "company": "name", "website": "domain if stated, else null",
"amount_usd_m": approximate amount in USD millions (number) or null, "round": "pre-seed|seed|series a|series b|later|unknown",
"country": "ISO-3166 alpha-2 of the company's HQ if stated, else null", "sector": "short English text",
"software_product": true if the company builds software, an app or a digital platform}}]}}"""
    data = ai._json(ai._call(settings.model_fast, EXTRACT_SYSTEM, prompt, max_tokens=6000, effort="low"))
    return data.get("items", [])


def collect(db: Session, log) -> dict:
    stats = {"headlines": 0, "rounds": 0, "added": 0, "no_domain": 0}
    if not settings.ai_enabled:
        log("Новости о раундах: нужен AI (ANTHROPIC_API_KEY)")
        return stats
    since = utcnow() - timedelta(days=max(3, settings.funding_lookback_days))
    seen_row = db.get(KV, SEEN_KEY)
    seen = list((seen_row.value if seen_row else None) or [])
    fresh = []
    with http_client(timeout=20) as client:
        for name, url, cc in FEEDS:
            for it in _items(client, name, url, since):
                if it["link"] in seen:
                    continue
                it["feed_country"] = cc
                fresh.append(it)
    stats["headlines"] = len(fresh)
    from .funding import find_domain
    for start in range(0, len(fresh), 25):
        batch = fresh[start:start + 25]
        try:
            found = _extract(batch)
        except Exception as exc:
            log(f"Новости о раундах: ошибка AI {exc}")
            continue
        for f in found:
            try:
                item = batch[int(f.get("i"))]
            except (TypeError, ValueError, IndexError):
                continue
            if not f.get("software_product") or not f.get("company"):
                continue
            rnd = (f.get("round") or "unknown").lower()
            amount = f.get("amount_usd_m")
            if rnd == "later" or (isinstance(amount, (int, float)) and amount > 60):
                continue  # поздние стадии — свой большой инженерный штат
            stats["rounds"] += 1
            domain = domain_from_url(f.get("website")) if f.get("website") else None
            if not domain:
                domain, _ = find_domain(f["company"])
            if not domain:
                stats["no_domain"] += 1
                continue
            country = (f.get("country") or item.get("feed_country") or "").upper()[:2] or None
            company = upsert_company(db, domain, f["company"], country, "news")
            if company is None:
                continue
            if not company.niche:
                company.niche = niches.from_text(f.get("sector") or "", ("startup",))
            money = f"${amount:g}M" if isinstance(amount, (int, float)) else "сумма не указана"
            title = f"Раунд {rnd if rnd != 'unknown' else ''} {money}: {item['title']}"[:300]
            sig = add_signal(db, company, "funding_round", title,
                             {"round": rnd, "amount_usd_m": amount, "sector": f.get("sector"),
                              "feed": item["feed"], "published": item["published"]},
                             item["link"], ROUND_STRENGTH.get(rnd, 0.5))
            stats["added"] += 1 if sig else 0
        db.commit()
    seen = (seen + [it["link"] for it in fresh])[-800:]
    if seen_row is None:
        db.add(KV(key=SEEN_KEY, value=seen))
    else:
        seen_row.value = seen
    db.commit()
    log(f"Новости о раундах: заголовков {stats['headlines']}, раундов {stats['rounds']}, "
        f"добавлено {stats['added']}, сайт не нашли {stats['no_domain']}")
    return stats
