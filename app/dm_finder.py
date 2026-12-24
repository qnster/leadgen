"""Прямые контакты ЛПРа с сайта самой компании: страницы команды, «о нас», основателей и руководства,
авторов блога, контакты. Берём только то, что компания опубликовала сама: личные LinkedIn, X, Telegram,
WhatsApp. Найденные профили сверяются с именами известных руководителей (SEC Form D, бриф).

Не используем: профили GitHub (правила GitHub запрещают брать оттуда данные пользователей для незапрошенных
сообщений), профили Hacker News и каталог YC (правила YC запрещают сбор контактов пользователей), LinkedIn
(парсинг запрещён его правилами)."""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urljoin, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from .collectors.common import http_client
from .collectors.local_business import add_social
from .models import Company
from .utils import utcnow

PAGE_HINTS = re.compile(r"team|about|founder|leadership|people|management|our-story|who-we-are|meet|crew|staff|"
                        r"board|author|company|contact|kontakt|impressum|imprint|press", re.I)
PATHS = ["/about", "/about-us", "/team", "/our-team", "/company", "/leadership", "/founders", "/people", "/contact"]
MAX_PAGES = 14
RECHECK_DAYS = 30

LINKEDIN_RE = re.compile(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([A-Za-z0-9\-_%]{2,100})", re.I)
X_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:#!/)?@?([A-Za-z0-9_]{2,15})(?=[/\"'?#\s<]|$)", re.I)
TG_RE = re.compile(r"https?://(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{4,31})(?![A-Za-z0-9_/])")
WA_RE = re.compile(r"(?:https?://wa\.me/|https?://api\.whatsapp\.com/send/?\?phone=|whatsapp://send\?phone=)\+?(\d{8,15})")
X_SKIP = {"share", "intent", "home", "i", "hashtag", "search", "login", "signup", "privacy", "tos", "settings",
          "explore", "notifications", "messages", "twitter", "x", "about", "jobs", "status", "en", "web"}
TG_SKIP = {"share", "joinchat", "addstickers", "proxy", "socks", "iv", "setlanguage"}


def _links(base: str, html: str) -> list[str]:
    host = urlparse(base).hostname
    out = []
    for href in re.findall(r"""href=["']([^"'#]+)""", html, re.I):
        url = urljoin(base + "/", href)
        u = urlparse(url)
        if u.scheme.startswith("http") and u.hostname == host and PAGE_HINTS.search(u.path):
            clean = url.split("?")[0].rstrip("/")
            if clean not in out and not re.search(r"\.(pdf|jpg|jpeg|png|svg|zip|webp)$", clean, re.I):
                out.append(clean)
    return out


def crawl(domain: str) -> dict:
    """Сеть, без базы: главная + страницы команды/о нас/контактов → найденные личные ссылки."""
    found = {"linkedin": {}, "x": {}, "telegram": {}, "whatsapp": {}}
    pages: dict[str, str] = {}
    try:
        with http_client(timeout=15) as h:
            home = None
            for base in (f"https://{domain}", f"https://www.{domain}", f"http://{domain}"):
                try:
                    r = h.get(base)
                    if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                        home = str(r.url).rstrip("/")
                        pages[home] = r.text
                        break
                except Exception:
                    continue
            if not home:
                return {"error": "сайт не открылся"}
            root = f"{urlparse(home).scheme}://{urlparse(home).hostname}"
            urls = _links(root, pages[home]) + [root + p for p in PATHS]
            urls = list(dict.fromkeys(u for u in urls if u.rstrip("/") != home))[:MAX_PAGES]

            def get(u):
                try:
                    r = h.get(u)
                    if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                        return u, r.text
                except Exception:
                    pass
                return None

            with ThreadPoolExecutor(5) as ex:
                for res in ex.map(get, urls):
                    if res:
                        pages[res[0]] = res[1]
    except Exception as exc:
        return {"error": str(exc)[:200]}
    for url, html in pages.items():
        for m in LINKEDIN_RE.finditer(html):
            found["linkedin"].setdefault("in/" + m.group(1).rstrip("/"), url)
        for m in X_RE.finditer(html):
            if m.group(1).lower() not in X_SKIP:
                found["x"].setdefault(m.group(1), url)
        for m in TG_RE.finditer(html):
            if m.group(1).lower() not in TG_SKIP:
                found["telegram"].setdefault(m.group(1), url)
        for m in WA_RE.finditer(html):
            found["whatsapp"].setdefault(m.group(1), url)
    found["pages"] = len(pages)
    return found


def _needs(c: Company) -> bool:
    from . import channels
    if channels.has_dm(channels.available(c)):
        return False
    last = (c.audit or {}).get("dm_crawl")
    if last:
        try:
            from datetime import datetime
            if utcnow() - datetime.fromisoformat(last) < timedelta(days=RECHECK_DAYS):
                return False
        except ValueError:
            pass
    return bool(c.domain)


def find(db: Session, log=print, limit: int = 80) -> dict:
    """Ищет личные соцсети и мессенджеры ЛПРов на сайтах лучших лидов, у которых их ещё нет.
    Новым лидам с найденным контактом сразу пишет сообщения (со скриншотом продукта)."""
    from . import channels
    from .metrics import TASK_STATUSES
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.campaign.is_(None), Company.tier.in_(["A", "B"]),
                                            Company.status.in_(TASK_STATUSES))
                      .order_by(Company.score.desc().nullslast()).limit(1000)).all()
    todo = [c for c in rows if _needs(c)][:limit]
    if not todo:
        log("ЛПР в соцсетях: проверять нечего")
        return {"checked": 0, "found": 0}
    log(f"ЛПР в соцсетях: проверяю сайты {len(todo)} компаний")
    with ThreadPoolExecutor(8) as ex:
        results = dict(zip([c.id for c in todo], ex.map(lambda c: crawl(c.domain), todo)))
    newly = []
    for c in todo:
        res = results.get(c.id) or {}
        for kind in ("linkedin", "x", "telegram", "whatsapp"):
            for handle, src in (res.get(kind) or {}).items():
                url = {"linkedin": f"https://www.linkedin.com/{handle}", "x": f"https://x.com/{handle}",
                       "telegram": f"https://t.me/{handle}", "whatsapp": f"https://wa.me/{handle}"}[kind]
                add_social(db, c, kind, handle, url, src)
        c.audit = {**(c.audit or {}), "dm_crawl": utcnow().isoformat(timespec="seconds"),
                   "dm_crawl_pages": res.get("pages"), **({"dm_crawl_error": res["error"]} if res.get("error") else {})}
        db.flush()
        db.refresh(c)
        if channels.has_dm(channels.available(c)):
            newly.append(c)
    db.commit()
    log(f"ЛПР в соцсетях: найден прямой контакт у {len(newly)} из {len(todo)} компаний"
        + (": " + ", ".join(c.name for c in newly[:15]) if newly else ""))
    # Сразу готовим короткие сообщения для новых лидов в задачах
    from .pipeline import with_channel_messages
    written = 0
    for c in newly:
        try:
            c.brief = with_channel_messages(c, dict(c.brief or {}))
            db.commit()
            written += 1
        except Exception as exc:
            db.rollback()
            log(f"  {c.name}: не удалось написать сообщения ({str(exc)[:120]})")
    return {"checked": len(todo), "found": len(newly), "written": written}
