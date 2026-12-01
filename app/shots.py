"""Скриншот продукта лида: экран приложения из App Store (официальный iTunes Lookup API) или мобильная
версия сайта (Google PageSpeed Insights отдаёт финальный скриншот страницы). Оба источника бесплатные.
По скриншоту AI задаёт короткий вопрос о конкретной вещи, которую видно на экране."""
import base64
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .collectors.common import http_client
from .config import settings
from .models import Company, Shot
from .utils import utcnow

APP_ID_RE = re.compile(r"/id(\d{6,})")
RETRY_DAYS = 7


def _app_ids(c: Company) -> list[str]:
    ids = []
    for s in c.signals:
        if s.type in ("app_low_rating", "app_stale") and s.evidence_url:
            m = APP_ID_RE.search(s.evidence_url)
            if m:
                ids.append(m.group(1))
    for ref in (c.audit or {}).get("app_links", []):
        if str(ref).startswith("ios:"):
            ids.append(str(ref).split(":", 1)[1])
    return list(dict.fromkeys(ids))


def fetch_app_shot(c: Company) -> dict | None:
    ids = _app_ids(c)
    if not ids:
        return None
    cc = {"GB": "gb", "CA": "ca", "AU": "au"}.get(c.country or "", "us")
    try:
        with http_client(timeout=20) as h:
            r = h.get("https://itunes.apple.com/lookup", params={"id": ids[0], "country": cc})
        app = (r.json().get("results") or [None])[0]
    except Exception:
        return None
    if not app:
        return None
    urls = app.get("screenshotUrls") or app.get("ipadScreenshotUrls") or []
    if not urls:
        return None
    return {"kind": "app", "url": urls[0], "label": f"{app.get('trackName')} · App Store",
            "extra": urls[1:3]}


def fetch_site_shot(c: Company) -> dict | None:
    if not c.domain:
        return None
    params = [("url", f"https://{c.domain}"), ("strategy", "mobile"), ("category", "performance")]
    if settings.pagespeed_key:
        params.append(("key", settings.pagespeed_key))
    try:
        with http_client(timeout=90) as h:
            r = h.get("https://www.googleapis.com/pagespeedonline/v5/runPagespeed", params=params)
        if r.status_code != 200:
            return {"error": f"PageSpeed HTTP {r.status_code}"}
        data = (r.json().get("lighthouseResult", {}).get("audits", {}).get("final-screenshot", {})
                .get("details", {}).get("data"))
    except Exception as exc:
        return {"error": str(exc)[:200]}
    if not data or "," not in data:
        return None
    b64 = data.split(",", 1)[1]
    try:
        base64.b64decode(b64[:100] + "==")
    except Exception:
        return None
    return {"kind": "site", "data": b64, "label": f"{c.domain} · мобильная версия"}


def fetch_thum(c: Company) -> dict | None:
    """Скриншот первого экрана сайта через бесплатный thum.io (без ключа, PNG)."""
    if not c.domain:
        return None
    try:
        with http_client(timeout=60) as h:
            r = h.get(f"https://image.thum.io/get/width/600/crop/900/noanimate/https://{c.domain}")
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/") or len(r.content) < 8000:
            return {"error": f"thum.io HTTP {r.status_code}"}
    except Exception as exc:
        return {"error": str(exc)[:200]}
    return {"kind": "site", "data": base64.b64encode(r.content).decode(), "label": f"{c.domain} · сайт"}


def fetch(c: Company) -> dict | None:
    """Приложение важнее сайта: вопрос по экрану приложения цепляет сильнее. Сайт — thum.io, запасной — PageSpeed."""
    app = fetch_app_shot(c)
    if app:
        return app
    site = fetch_thum(c)
    if site and not site.get("error"):
        return site
    return (fetch_site_shot(c) if settings.pagespeed_key else None) or site


def media_type(b64: str) -> str:
    head = base64.b64decode(b64[:24] + "=" * (-len(b64[:24]) % 4))
    if head[1:4] == b"PNG":
        return "image/png"
    if head[:4] == b"RIFF":
        return "image/webp"
    return "image/jpeg"


def get(db: Session, cid: int) -> Shot | None:
    return db.get(Shot, cid)


def ensure(db: Session, c: Company, prefetched: dict | None = None) -> Shot | None:
    """Скриншот лида: берёт сохранённый или снимает новый (повтор неудачи — не чаще раза в неделю)."""
    s = db.get(Shot, c.id)
    if s and (s.url or s.data):
        return s
    if s and s.checked_at and utcnow() - s.checked_at < timedelta(days=RETRY_DAYS) and prefetched is None:
        return None
    got = prefetched if prefetched is not None else fetch(c)
    if s is None:
        s = Shot(company_id=c.id)
        db.add(s)
    s.checked_at = utcnow()
    if got and not got.get("error"):
        s.kind, s.url, s.data, s.label = got["kind"], got.get("url"), got.get("data"), got.get("label")
    else:
        s.error = (got or {}).get("error") or "нет скриншота"
    db.flush()
    return s if (s.url or s.data) else None


def prefetch(companies: list[Company], workers: int = 6) -> dict[int, dict | None]:
    """Снимает скриншоты параллельно (только сеть, без базы) — PageSpeed отвечает 10–40 секунд."""
    with ThreadPoolExecutor(workers) as ex:
        return dict(zip([c.id for c in companies], ex.map(fetch, companies)))


def missing(db: Session, companies: list[Company]) -> list[Company]:
    have = {s.company_id: s for s in db.scalars(select(Shot).where(Shot.company_id.in_([c.id for c in companies])))}
    out = []
    for c in companies:
        s = have.get(c.id)
        if s and (s.url or s.data):
            continue
        if s and s.checked_at and utcnow() - s.checked_at < timedelta(days=RETRY_DAYS):
            continue
        out.append(c)
    return out


def image_block(s: Shot | None) -> dict | None:
    """Картинка для Claude: по ссылке (App Store) или base64 (PageSpeed, JPEG)."""
    if not s:
        return None
    if s.url:
        return {"type": "image", "source": {"type": "url", "url": s.url}}
    if s.data:
        return {"type": "image", "source": {"type": "base64", "media_type": media_type(s.data), "data": s.data}}
    return None
