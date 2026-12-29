import contextvars
from datetime import datetime, timezone
from urllib.parse import urlparse


# Действие сделано на компьютере без сети и пришло позже: записываем его настоящим временем, см. sync.py
ACT_AT: contextvars.ContextVar = contextvars.ContextVar("act_at", default=None)


def utcnow() -> datetime:
    """Naive UTC: so SQLite and Postgres store the same thing."""
    return ACT_AT.get() or datetime.now(timezone.utc).replace(tzinfo=None)


def parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):  # Lever: epoch ms
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).replace(tzinfo=None)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, OSError):
        return None


# Домены, которые не являются сайтом компании
_NOT_COMPANY = (
    "apple.com", "google.com", "facebook.com", "instagram.com", "linkedin.com",
    "twitter.com", "x.com", "youtube.com", "tiktok.com", "github.com", "github.io",
    "linktr.ee", "medium.com", "wordpress.com", "blogspot.com", "notion.site",
    "sites.google.com", "wixsite.com", "carrd.co", "bit.ly",
)


def domain_from_url(url: str | None) -> str | None:
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return None
    if any(host == d or host.endswith("." + d) for d in _NOT_COMPANY):
        return None
    return registrable(host)


_tld = None


def registrable(host: str) -> str:
    """Один ключ на компанию: local.firestone.com, web.didiglobal.com → основной домен.
    Платформенные поддомены (shop.myshopify.com, app.vercel.app) остаются отдельными компаниями."""
    global _tld
    try:
        if _tld is None:
            import tldextract
            _tld = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)
        ext = _tld(host)
        if ext.domain and ext.suffix:
            return f"{ext.domain}.{ext.suffix}"
    except Exception:
        pass
    return host


def email_domain_matches(email: str, domain: str) -> bool:
    d = email.rsplit("@", 1)[-1].lower()
    return d == domain or d.endswith("." + domain) or domain.endswith("." + d)


def memory_mb() -> str | None:
    """«текущая / пиковая» память процесса в МБ (только Linux, на Render); на Windows — None."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            vals = {k: int(v.split()[0]) // 1024 for k, v in (ln.split(":", 1) for ln in f if ":" in ln)
                    if k in ("VmRSS", "VmHWM")}
        return f"{vals.get('VmRSS')} / пик {vals.get('VmHWM')} МБ"
    except (OSError, ValueError):
        return None
