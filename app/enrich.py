"""Обогащение: обход сайта компании, поиск опубликованных email, признаки платформы,
аудит PageSpeed (скорость + доступность). Всё бесплатно."""
import html as htmllib
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urljoin, urlparse

import dns.exception
import dns.resolver
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from .collectors.common import add_signal, http_client, is_suppressed
from .config import settings
from .models import Company, Contact
from .utils import email_domain_matches, utcnow

PATHS = ["", "/contact", "/contact-us", "/about", "/about-us", "/team", "/company", "/impressum"]
# Страницы, где обычно лежат контакты и имена владельцев — ищем их по ссылкам с главной
LINK_HINTS = re.compile(r"contact|about|team|people|leadership|founder|our-story|who-we-are|impressum|imprint|"
                        r"kontakt|legal|privacy|get-in-touch|book|appointment", re.I)
MAX_PAGES = 10
CF_EMAIL_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"|/cdn-cgi/l/email-protection#([0-9a-fA-F]+)')
OBFUSCATED_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]{1,64})[ \t]{0,3}"
                           r"(?:\[at\]|\(at\)|\{at\}|[ \t]at[ \t]|&#64;|\[@\])[ \t]{0,3}"
                           r"([A-Za-z0-9-]{1,63}(?:[ \t]{0,3}(?:\.|\[dot\]|\(dot\)|[ \t]dot[ \t])[ \t]{0,3}"
                           r"[A-Za-z0-9-]{1,63}){1,4})", re.I)
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,4}"
                      r"\.[A-Za-z]{2,24}(?![A-Za-z0-9-])")
MAX_SCAN = 500_000  # на одну страницу: огромные страницы режем перед поиском адресов
BAD_EMAIL_END = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
GENERIC = {"info", "hello", "contact", "office", "team", "sales", "mail", "enquiries", "inquiries", "hi",
           "partners", "partnerships", "business", "bd", "admin"}
# Адреса, на которые продавать нельзя или бессмысленно
SKIP_LOCAL = {"privacy", "legal", "press", "media", "jobs", "careers", "billing", "accounts", "webmaster",
              "abuse", "security", "dpo", "gdpr", "support", "help", "feedback", "hr", "recruiting", "investors",
              "ir", "compliance", "dmca", "copyright", "service", "customerservice", "returns", "orders",
              "optout", "stateoptout", "unsubscribe", "trust", "recruit", "talent", "personal", "jobs",
              "accessibility", "ethics", "whistleblower", "noreply", "bounce", "postmaster", "hostmaster"}
# Плейсхолдеры из шаблонов и скриптов, а не реальные адреса
JUNK_LOCAL = {"website", "subpages", "email", "name", "user", "username", "example", "test", "your", "yourname",
              "you", "someone", "firstname", "first.last", "john.doe", "johndoe", "sentry", "wixpress"}
PLATFORMS = [
    ("bubble", ["bubbleapps.io", "bubble.io/", "/package/run_js/"]),
    ("lovable", ["lovable.app", "lovable-tagger", "gptengineer"]),
    ("bolt", ["bolt.new", "bolt.host"]),
    ("replit", [".replit.app", "replit.com/@"]),
    ("flutterflow", ["flutterflow"]),
    ("adalo", ["adalo.com"]),
    ("glide", ["glideapp"]),
    ("webflow", ['content="webflow"']),
    ("shopify", ["cdn.shopify.com"]),
    ("wix", ["wixstatic.com"]),
    ("wordpress", ["wp-content"]),
]
NOCODE = {"bubble", "lovable", "bolt", "replit", "flutterflow", "adalo", "glide"}
TLD_COUNTRY = [(".co.uk", "GB"), (".uk", "GB"), (".com.au", "AU"), (".au", "AU"), (".ca", "CA"),
               (".de", "DE"), (".at", "AT"), (".fr", "FR"), (".nl", "NL"), (".se", "SE"), (".fi", "FI"),
               (".dk", "DK"), (".it", "IT"), (".es", "ES"), (".pl", "PL"), (".ie", "IE"), (".be", "BE"),
               (".ch", "CH"), (".no", "NO"), (".pt", "PT"), (".us", "US")]
SOCIAL_RE = {
    "telegram": re.compile(r"https?://(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{4,31})(?![A-Za-z0-9_/])"),
    "whatsapp": re.compile(r"(?:https?://wa\.me/|https?://api\.whatsapp\.com/send/?\?phone=|whatsapp://send\?phone=)"
                           r"\+?(\d{8,15})"),
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/([A-Za-z0-9_.]{2,30})/?(?=[\"'?#\s<])"),
    "facebook": re.compile(r"https?://(?:www\.|m\.)?facebook\.com/([A-Za-z0-9.\-]{3,60})/?(?=[\"'?#\s<])"),
    "linkedin": re.compile(r"https?://(?:www\.)?linkedin\.com/((?:company|in)/[A-Za-z0-9\-_%]{2,80})"),
}
TG_SKIP = {"share", "joinchat", "addstickers", "proxy", "socks", "iv", "setlanguage"}
SOCIAL_SKIP = {"sharer", "sharer.php", "share", "tr", "plugins", "dialog", "p", "explore", "reel", "stories",
               "accounts", "privacy", "help", "policies", "watch", "groups", "events", "pages", "profile.php"}
COPYRIGHT_RE =re.compile(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(\d{4})", re.I)


# Вакансии: ссылки на job-борды с сайта компании — точнее, чем угадывать адрес борда
ATS_RE = {
    "greenhouse": re.compile(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]{2,60})"),
    "lever": re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]{2,60})"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]{2,60})"),
    "workable": re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]{2,60})"),
    "recruitee": re.compile(r"https?://([A-Za-z0-9-]{2,60})\.recruitee\.com"),
    "smartrecruiters": re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]{2,60})"),
    "bamboohr": re.compile(r"https?://([A-Za-z0-9-]{2,60})\.bamboohr\.com"),
}
ATS_SKIP = {"embed", "api", "www", "jobs", "careers", "v1", "js", "static", "assets", "app"}
# Сервисы записи и бронирования: если они есть, нельзя писать лиду «у вас нет онлайн-записи»
BOOKING_TOOLS = [
    ("Calendly", ["calendly.com"]), ("Acuity", ["acuityscheduling.com"]), ("Mindbody", ["mindbodyonline.com", "healcode.com"]),
    ("Jane App", ["janeapp.com"]), ("Cliniko", ["cliniko.com"]), ("Vagaro", ["vagaro.com"]), ("Fresha", ["fresha.com"]),
    ("Square Appointments", ["squareup.com/appointments", "square.site/book"]), ("Setmore", ["setmore.com"]),
    ("SimplyBook", ["simplybook."]), ("Booksy", ["booksy.com"]), ("Zocdoc", ["zocdoc.com"]),
    ("HotDoc", ["hotdoc.com.au"]), ("HealthEngine", ["healthengine.com.au"]), ("Nookal", ["nookal.com"]),
    ("NexHealth", ["nexhealth.com"]), ("LocalMed", ["localmed.com"]), ("Dentally", ["dentally.co"]),
    ("Glofox", ["glofox.com"]), ("Mariana Tek", ["marianatek.com"]), ("WellnessLiving", ["wellnessliving.com"]),
    ("ClassPass", ["classpass.com"]), ("Timely", ["gettimely.com"]), ("OpenTable", ["opentable."]),
    ("Resy", ["resy.com"]), ("SevenRooms", ["sevenrooms.com"]), ("Tock", ["exploretock.com"]),
    ("ServiceTitan", ["servicetitan.com"]), ("Housecall Pro", ["housecallpro.com"]), ("Jobber", ["getjobber.com"]),
    ("Cloudbeds", ["cloudbeds.com"]), ("SiteMinder", ["siteminder.com", "thebookingbutton"]), ("Clio", ["clio.com"]),
]
APP_LINK_RE = re.compile(r"https?://(?:apps|itunes)\.apple\.com/[a-z/-]*?app/[^\s\"'<>]*?id(\d{6,12})"
                         r"|https?://play\.google\.com/store/apps/details\?id=([A-Za-z0-9_.]+)")


def detect_tools(pages: dict[str, str]) -> dict:
    """Job-борд, сервисы записи и ссылки на мобильные приложения, найденные на страницах сайта."""
    blob = "\n".join(pages.values())
    low = blob.lower()
    out: dict = {}
    for ats, rx in ATS_RE.items():
        for m in rx.finditer(blob):
            slug = m.group(1).strip("/").split("/")[0]
            if slug.lower() not in ATS_SKIP:
                out["ats"] = {"ats": ats, "token": slug, "source": "site"}
                break
        if "ats" in out:
            break
    booking = [name for name, marks in BOOKING_TOOLS if any(mk in low for mk in marks)]
    if booking:
        out["booking_tools"] = booking[:4]
    apps = []
    for m in APP_LINK_RE.finditer(blob):
        ref = f"ios:{m.group(1)}" if m.group(1) else f"android:{m.group(2)}"
        if ref not in apps:
            apps.append(ref)
    if apps:
        out["app_links"] = apps[:4]
    return out


WP_RE = re.compile(r'<meta[^>]+name=["\']generator["\'][^>]+content=["\']WordPress ([0-9.]+)', re.I)
JQ_RE = re.compile(r"jquery[-.]?(?:min[-.])?([123])\.[0-9]+(?:\.[0-9]+)?(?:\.min)?\.js|jquery(?:\.min)?\.js\?ver=([123])\.[0-9.]+",
                   re.I)


def outdated_tech(html: str) -> list[str]:
    """Старый WordPress (уязвимости) и jQuery 1–2 (сайт не обновлялся годами)."""
    found = []
    m = WP_RE.search(html)
    if m:
        try:
            major, minor = (int(x) for x in m.group(1).split(".")[:2])
            if (major, minor) < (6, 3):
                found.append(f"WordPress {m.group(1)}")
        except ValueError:
            pass
    j = JQ_RE.search(html)
    if j and (j.group(1) or j.group(2)) in ("1", "2"):
        found.append(f"jQuery {j.group(1) or j.group(2)}.x")
    return found


def ssl_days_left(domain: str) -> int | None:
    """Сколько дней до окончания SSL-сертификата (None — не удалось проверить)."""
    import socket
    import ssl
    from datetime import datetime
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((domain, 443), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=domain) as ss:
                exp = datetime.strptime(ss.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z")
        return (exp - datetime.utcnow()).days
    except Exception:
        return None


GENERIC_2LETTER = {".io", ".co", ".ai", ".me", ".tv", ".gg", ".ly", ".so", ".to", ".fm", ".app", ".dev"}


def country_from_domain(domain: str) -> str | None:
    for tld, cc in TLD_COUNTRY:
        if domain.endswith(tld):
            return cc
    tld = "." + domain.rsplit(".", 1)[-1]
    if len(tld) == 3 and tld not in GENERIC_2LETTER:  # другие ccTLD (.sa, .br…) — страна без правил
        return tld[1:].upper()
    return None


def has_mx(domain: str) -> bool | None:
    """True/False — точно знаем; None — DNS не ответил (не блокируем адрес)."""
    resolvers = [dns.resolver.Resolver()]
    public = dns.resolver.Resolver(configure=False)
    public.nameservers = ["1.1.1.1", "8.8.8.8"]
    resolvers.append(public)
    for r in resolvers:
        try:
            return len(r.resolve(domain, "MX", lifetime=5)) > 0
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False
        except (dns.exception.DNSException, OSError):
            continue
    return None


_PAGESPEED_PAUSE = {"until": None}


def run_pagespeed(url: str) -> dict | None:
    from .utils import utcnow
    from datetime import timedelta
    if _PAGESPEED_PAUSE["until"] and utcnow() < _PAGESPEED_PAUSE["until"]:
        return None
    params = [("url", url), ("strategy", "mobile"), ("category", "performance"), ("category", "accessibility")]
    if settings.pagespeed_key:
        params.append(("key", settings.pagespeed_key))
    try:
        with http_client(timeout=90) as c:
            r = c.get("https://www.googleapis.com/pagespeedonline/v5/runPagespeed", params=params)
        if r.status_code == 429:
            _PAGESPEED_PAUSE["until"] = utcnow() + timedelta(hours=1)
            return {"error": "HTTP 429 — лимит без ключа, PageSpeed пропускается час (добавьте PAGESPEED_API_KEY)"}
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}"}
        lh = r.json().get("lighthouseResult", {})
        cats = lh.get("categories", {})
        audits = lh.get("audits", {})
        failed_a11y = [a.get("title") for a in audits.values()
                       if a.get("score") == 0 and a.get("scoreDisplayMode") == "binary"
                       and a.get("id", "") in {"color-contrast", "image-alt", "label", "link-name", "button-name",
                                               "document-title", "html-has-lang", "heading-order", "meta-viewport"}]
        return {
            "performance": cats.get("performance", {}).get("score"),
            "accessibility": cats.get("accessibility", {}).get("score"),
            "lcp": audits.get("largest-contentful-paint", {}).get("displayValue"),
            "cls": audits.get("cumulative-layout-shift", {}).get("displayValue"),
            "a11y_failures": failed_a11y[:8],
            "checked_at": utcnow().isoformat(timespec="seconds"),
        }
    except Exception as exc:
        return {"error": str(exc)[:200]}


def _cf_decode(hexstr: str) -> str:
    """Cloudflare прячет email на сайтах — декодируем (XOR с первым байтом)."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def extract_emails(html: str) -> set[str]:
    html = html[:MAX_SCAN]
    out = set(EMAIL_RE.findall(htmllib.unescape(unquote(html))))
    for a, b in CF_EMAIL_RE.findall(html):
        dec = _cf_decode(a or b)
        if "@" in dec:
            out.add(dec)
    for user, dom in OBFUSCATED_RE.findall(htmllib.unescape(html)):
        dom = re.sub(r"\s*(?:\[dot\]|\(dot\)|\s+dot\s+)\s*", ".", dom, flags=re.I).replace(" ", "")
        if "." in dom:
            out.add(f"{user}@{dom}")
    return out


def find_contact_form(pages: dict[str, str]) -> str | None:
    for url, html in pages.items():
        low = html.lower()
        if "<form" in low and ("textarea" in low or 'type="email"' in low):
            for m in re.finditer(r"<form[^>]*>(.*?)</form>", low, re.S):
                body = m.group(1)
                if ("textarea" in body or 'type="email"' in body) and 'type="password"' not in body:
                    return url
    return None


def _candidate_links(home_url: str, html: str) -> list[str]:
    host = urlparse(home_url).hostname
    links = []
    for href in re.findall(r"""href=["']([^"'#]+)""", html, re.I):
        url = urljoin(home_url + "/", href)
        u = urlparse(url)
        if u.scheme.startswith("http") and u.hostname == host and LINK_HINTS.search(u.path):
            clean = url.split("?")[0].rstrip("/")
            if clean not in links and not re.search(r"\.(pdf|jpg|png|zip)$", clean, re.I):
                links.append(clean)
    return links


def _text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def enrich(db: Session, company: Company, log=print) -> None:
    pages: dict[str, str] = {}
    home_url = None
    with http_client(timeout=12) as c:
        for base in (f"https://{company.domain}", f"https://www.{company.domain}", f"http://{company.domain}"):
            try:
                r = c.get(base)
                if r.status_code < 400 and "html" in r.headers.get("content-type", ""):
                    home_url = str(r.url).rstrip("/")
                    pages[home_url] = r.text
                    break
            except Exception:
                continue
        if not home_url:
            company.status = "unreachable"
            company.error = "Сайт не открылся"
            return
        # Сначала страницы, на которые реально ведут ссылки с главной, потом стандартные пути
        urls = _candidate_links(home_url, pages[home_url])
        urls += [home_url + p for p in PATHS[1:] if home_url + p not in urls]

        def fetch(u):
            try:
                r = c.get(u)
                if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                    return str(r.url).rstrip("/"), r.text
            except Exception:
                pass
            return None

        with ThreadPoolExecutor(6) as pool:
            for res in pool.map(fetch, urls[:MAX_PAGES + 4]):
                if res and res[0] not in pages and len(pages) <= MAX_PAGES:
                    pages[res[0]] = res[1]

    # Контакты: только адреса на домене компании, с URL-доказательством
    found: dict[str, str] = {}
    for url, html in pages.items():
        for raw in extract_emails(html):
            e = re.sub(r"^(?:u003[ec]|x3[ec]|20)+", "", raw.lower().strip("."))  # хвосты экранирования из JSON/URL
            local, _, dom = e.partition("@")
            if len(local) < 2 or dom.startswith("www.") or local in JUNK_LOCAL:
                continue
            if e.endswith(BAD_EMAIL_END) or e.startswith(("noreply", "no-reply", "donotreply")):
                continue
            if not email_domain_matches(e, company.domain) or e in found:
                continue
            if re.split(r"[.+_-]", e.split("@")[0])[0] in SKIP_LOCAL:
                continue
            found[e] = url
    mx = has_mx(company.domain) if found else None
    existing = {ct.email for ct in company.contacts}
    for e, url in found.items():
        if e in existing or is_suppressed(db, e):
            continue
        local = e.split("@")[0]
        company.contacts.append(Contact(email=e, source_url=url, mx_ok=mx,
                                        is_generic=local in GENERIC or local.split(".")[0] in GENERIC))

    home_html = pages[home_url]
    company.page_text = " ".join(_text(h) for h in pages.values())[:15000]

    # Соцсети и мессенджеры, опубликованные на сайте
    from .collectors.local_business import add_social
    for url, html in pages.items():
        for kind, rx in SOCIAL_RE.items():
            for m in rx.finditer(html):
                handle = m.group(1)
                if kind == "telegram" and handle.lower() in TG_SKIP:
                    continue
                if kind in ("instagram", "facebook") and handle.lower() in SOCIAL_SKIP:
                    continue
                add_social(db, company, kind, handle, m.group(0), url)
    low_home = home_html.lower()
    if 'name="viewport"' not in low_home and "name='viewport'" not in low_home:
        add_signal(db, company, "no_mobile", "На сайте нет мобильной вёрстки (нет meta viewport)", {}, home_url, 0.55)
    if home_url.startswith("http://"):
        add_signal(db, company, "no_https", "Сайт открывается без HTTPS", {}, home_url, 0.4)
    if not company.country:
        company.country = country_from_domain(company.domain)

    low = home_html.lower()
    platform = next((name for name, marks in PLATFORMS if any(m in low for m in marks)), None)
    audit = dict(company.audit or {})
    audit["platform"] = platform
    if platform in NOCODE:
        add_signal(db, company, "nocode_platform", f"Продукт/сайт сделан на {platform}",
                   {"platform": platform}, home_url, 0.55)
    old_tech = outdated_tech(home_html)
    if old_tech:
        audit["outdated_tech"] = old_tech
        add_signal(db, company, "outdated_tech", "Устаревшая платформа сайта: " + ", ".join(old_tech),
                   {"tech": old_tech}, home_url, 0.5)
    if home_url.startswith("https://"):
        days = ssl_days_left(home_url.split("/")[2])
        if days is not None:
            audit["ssl_days_left"] = days
            if days <= 21:
                add_signal(db, company, "ssl_expiring",
                           f"SSL-сертификат сайта истекает через {days} дн." if days >= 0 else "SSL-сертификат истёк",
                           {"days_left": days}, home_url, 0.6)
    years = [int(y) for y in COPYRIGHT_RE.findall(home_html) if 1995 < int(y) <= utcnow().year]
    if years and max(years) <= utcnow().year - 3:
        audit["copyright_year"] = max(years)
        add_signal(db, company, "outdated_site", f"В футере сайта © {max(years)}",
                   {"year": max(years)}, home_url, 0.3)

    if settings.pagespeed_enabled:
        ps = run_pagespeed(home_url)
        audit["pagespeed"] = ps
        if ps and "error" not in ps:
            perf, a11y = ps.get("performance"), ps.get("accessibility")
            if perf is not None and perf < 0.5:
                add_signal(db, company, "slow_site", f"Скорость мобильной версии {round(perf * 100)}/100",
                           ps, home_url, 0.45 if perf >= 0.3 else 0.6)
            if a11y is not None and a11y < 0.8:
                add_signal(db, company, "accessibility",
                           f"Доступность {round(a11y * 100)}/100 (риск EAA/ADA)", ps, home_url, 0.45)
        elif ps:
            log(f"PageSpeed {company.domain}: {ps.get('error')}")
    form = find_contact_form(pages)
    if form:
        audit["contact_form"] = form
    tools = detect_tools(pages)
    if tools.get("ats") and not audit.get("ats"):
        audit["ats"] = tools["ats"]
    for key in ("booking_tools", "app_links"):
        if tools.get(key):
            audit[key] = tools[key]
    audit["pages_crawled"] = len(pages)
    audit["home_url"] = home_url
    company.audit = audit
    company.status = "enriched"
    company.error = None
