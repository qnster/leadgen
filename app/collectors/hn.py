"""Hacker News: ежемесячные треды «Who is hiring?» и «Freelancer? Seeking freelancer?».

Бесплатно, без ключа (HN Algolia API). «Seeking freelancer» — прямой запрос на подрядчика (самый сильный
сигнал, но их мало); «Who is hiring» — стартапы, которые нанимают разработчиков (повод предложить outstaff).
"""
import html as htmllib
import re

from sqlalchemy.orm import Session

from ..utils import domain_from_url
from .common import add_signal, http_client, upsert_company
from .jobs import DEV_RE, STACK_RE

API = "https://hn.algolia.com/api/v1/search_by_date"
SKIP_DOMAINS = ("ycombinator.com", "news.ycombinator.com", "notion.so", "docs.google.com", "forms.gle",
                "calendly.com", "wellfound.com", "angel.co", "workatastartup.com", "greenhouse.io", "lever.co",
                "ashbyhq.com", "linkedin.com", "github.com", "medium.com", "substack.com", "typeform.com",
                "smartrecruiters.com", "workable.com", "recruitee.com", "bamboohr.com", "breezy.hr", "jobvite.com",
                "workday.com", "myworkdayjobs.com", "icims.com", "rippling.com", "dover.com", "gem.com",
                "ycombinator.com", "jobs.ashbyhq.com", "bit.ly", "youtube.com", "arxiv.org", "doi.org",
                "wikipedia.org", "openreview.net", "x.com", "twitter.com")
COUNTRY_HINTS = [
    (r"\b(usa|u\.s\.|united states|san francisco|sf bay|bay area|new york|nyc|seattle|austin|boston|los angeles|"
     r"chicago|denver|miami|washington,? dc)\b", "US"),
    (r"\b(uk|united kingdom|london|manchester|edinburgh|bristol)\b", "GB"),
    (r"\b(canada|toronto|vancouver|montreal)\b", "CA"),
    (r"\b(australia|sydney|melbourne|brisbane)\b", "AU"),
    (r"\b(germany|berlin|munich)\b", "DE"), (r"\b(netherlands|amsterdam)\b", "NL"),
    (r"\b(france|paris)\b", "FR"), (r"\b(sweden|stockholm)\b", "SE"), (r"\b(finland|helsinki)\b", "FI"),
]


def _latest_story(client, query: str, author: str | None = None) -> dict | None:
    params = {"tags": "story" + (f",author_{author}" if author else ""), "hitsPerPage": 10}
    if query:
        params["query"] = query
    hits = client.get(API, params=params).json().get("hits", [])
    hits = [h for h in hits if query.strip('"').lower().split("?")[0] in (h.get("title") or "").lower()]
    return hits[0] if hits else None


def _comments(client, story_id: str) -> list[dict]:
    return client.get(API, params={"tags": f"comment,story_{story_id}", "hitsPerPage": 1000}).json().get("hits", [])


def _clean(text: str) -> str:
    text = re.sub(r"<p>", "\n", text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return htmllib.unescape(text)


def _domain(raw_html: str, text: str) -> str | None:
    for url in re.findall(r'href="([^"]+)"', raw_html or "") + re.findall(r"https?://[^\s)<>\"]+", text):
        d = domain_from_url(htmllib.unescape(url))
        if d and not any(d == s or d.endswith("." + s) for s in SKIP_DOMAINS):
            return d
    return None


def _country(text: str) -> str | None:
    low = text.lower()
    for rx, cc in COUNTRY_HINTS:
        if re.search(rx, low):
            return cc
    return None


def _post_emails(db, company, raw: str, url: str) -> None:
    """Email из поста на HN — опубликован самой компанией, с доказательством-ссылкой."""
    from ..enrich import GENERIC, SKIP_LOCAL, extract_emails
    from ..models import Contact
    from ..utils import email_domain_matches
    have = {ct.email for ct in company.contacts}
    for e in extract_emails(raw):
        e = e.lower().strip(".")
        local = e.split("@")[0]
        if e in have or not email_domain_matches(e, company.domain):
            continue
        if local.split(".")[0] in SKIP_LOCAL:
            continue
        company.contacts.append(Contact(email=e, source_url=url, is_generic=local in GENERIC))


def collect(db: Session, log) -> dict:
    stats = {"hiring": 0, "freelance": 0}
    with http_client(timeout=30) as client:
        story = _latest_story(client, "Who is hiring", author="whoishiring")
        if story:
            for c in _comments(client, story["objectID"]):
                if c.get("parent_id") != int(story["objectID"]):
                    continue  # только верхний уровень — сами вакансии, не ответы
                raw = c.get("comment_text") or ""
                text = _clean(raw)
                head = text.strip().split("\n", 1)[0]
                if not DEV_RE.search(text) or "|" not in head:
                    continue
                domain = _domain(raw, text)
                if not domain:
                    continue
                name = head.split("|")[0].strip()[:120]
                company = upsert_company(db, domain, name, _country(head) or _country(text), "hn")
                if company is None:
                    continue
                stack = bool(STACK_RE.search(text))
                sig = add_signal(db, company, "hiring_devs",
                                 f"HN «Who is hiring»: {head[:180]}",
                                 {"text": text[:1500], "stack_match": stack, "author": c.get("author")},
                                 f"https://news.ycombinator.com/item?id={c['objectID']}",
                                 0.65 if stack else 0.5)
                stats["hiring"] += 1 if sig else 0
                _post_emails(db, company, raw, f"https://news.ycombinator.com/item?id={c['objectID']}")
            db.commit()
        story = _latest_story(client, "\"Seeking freelancer\"")
        if story:
            for c in _comments(client, story["objectID"]):
                raw = c.get("comment_text") or ""
                text = _clean(raw)
                if not text.strip().upper().startswith("SEEKING FREELANCER"):
                    continue
                domain = _domain(raw, text)
                if not domain:
                    continue
                company = upsert_company(db, domain, None, _country(text), "hn")
                if company is None:
                    continue
                sig = add_signal(db, company, "freelancer_request", f"Ищут подрядчика на HN: {text[:180]}",
                                 {"text": text[:2000], "author": c.get("author")},
                                 f"https://news.ycombinator.com/item?id={c['objectID']}",
                                 0.95)
                stats["freelance"] += 1 if sig else 0
            db.commit()
    log(f"Hacker News: вакансий с сайтом {stats['hiring']}, запросов на подрядчика {stats['freelance']}")
    return stats
