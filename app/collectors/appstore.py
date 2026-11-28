"""Сигнал: приложения в App Store с низким рейтингом или давно без обновлений.

Бесплатно: iTunes Search API + RSS отзывов, ключ не нужен.
"""
from sqlalchemy.orm import Session

from ..enrich import country_from_domain
from ..utils import domain_from_url, parse_iso, utcnow
from .common import add_signal, http_client, load_seed, upsert_company

SEARCH_URL = "https://itunes.apple.com/search"
REVIEWS_URL = "https://itunes.apple.com/{cc}/rss/customerreviews/page=1/id={app_id}/sortby=mostrecent/json"


def fetch_low_reviews(client, cc: str, app_id: int, limit: int = 10) -> list[dict]:
    try:
        r = client.get(REVIEWS_URL.format(cc=cc, app_id=app_id))
        entries = r.json().get("feed", {}).get("entry", [])
    except Exception:
        return []
    if isinstance(entries, dict):
        entries = [entries]
    out = []
    for e in entries:
        rating = e.get("im:rating", {}).get("label")
        if rating is None:
            continue
        if int(rating) <= 2:
            out.append({
                "rating": int(rating),
                "title": e.get("title", {}).get("label", ""),
                "text": e.get("content", {}).get("label", "")[:600],
            })
        if len(out) >= limit:
            break
    return out


LOOKUP_URL = "https://itunes.apple.com/lookup"


def app_signal(db: Session, client, company, app: dict, cc: str, cfg: dict | None = None) -> bool:
    """Ставит сигнал по приложению компании: низкий рейтинг или давно без обновлений."""
    cfg = cfg or {}
    rating = app.get("averageUserRating")
    count = app.get("userRatingCount") or 0
    released = parse_iso(app.get("currentVersionReleaseDate"))
    age = (utcnow() - released).days if released else 0
    if app.get("primaryGenreName") in cfg.get("exclude_genres", ["Games"]):
        return False
    low = rating is not None and count >= cfg.get("min_ratings", 20) and rating < cfg.get("max_rating", 3.5)
    stale = age >= cfg.get("stale_days", 365)
    if not (low or stale):
        return False
    reviews = fetch_low_reviews(client, cc, app["trackId"]) if low else []
    detail = {
        "app": app.get("trackName"), "rating": rating, "ratings": count,
        "version": app.get("version"), "last_update": app.get("currentVersionReleaseDate"),
        "days_since_update": age, "genre": app.get("primaryGenreName"),
        "store_country": cc, "low_reviews": reviews,
    }
    if low:
        title = f"{app.get('trackName')}: рейтинг {rating:.1f} ({count} оценок)"
        sig = add_signal(db, company, "app_low_rating", title, detail, app.get("trackViewUrl"),
                         0.8 if rating < 3 else 0.65)
    else:
        title = f"{app.get('trackName')}: не обновлялось {age} дн."
        sig = add_signal(db, company, "app_stale", title, detail, app.get("trackViewUrl"),
                         0.6 if age > 730 else 0.5)
    return sig is not None


def check_company_apps(db: Session, client, company) -> int:
    """Перекрёстная проверка: приложения, на которые ссылается сайт компании, или поиск по названию."""
    cc = {"GB": "gb", "CA": "ca", "AU": "au"}.get(company.country or "", "us")
    apps = []
    ids = [ref.split(":", 1)[1] for ref in (company.audit or {}).get("app_links", []) if ref.startswith("ios:")]
    try:
        if ids:
            r = client.get(LOOKUP_URL, params={"id": ",".join(ids[:3]), "country": cc})
            apps = r.json().get("results", [])
        else:
            name = ((company.brief or {}).get("brand_name") or company.name or "").strip()
            if len(name) < 3:
                return 0
            r = client.get(SEARCH_URL, params={"term": name, "country": cc, "entity": "software", "limit": 5})
            apps = [a for a in r.json().get("results", [])
                    if domain_from_url(a.get("sellerUrl")) == company.domain]
    except Exception:
        return 0
    return sum(1 for a in apps if a.get("trackId") and app_signal(db, client, company, a, cc))


def collect(db: Session, log) -> dict:
    cfg = load_seed("appstore.json")
    stats = {"apps_seen": 0, "signals": 0}
    with http_client() as client:
        for cc in cfg["countries"]:
            for term in cfg["terms"]:
                try:
                    r = client.get(SEARCH_URL, params={"term": term, "country": cc,
                                                       "entity": "software", "limit": cfg.get("limit", 50)})
                    r.raise_for_status()
                    results = r.json().get("results", [])
                except Exception as exc:  # сеть/лимиты — идём дальше
                    log(f"App Store {cc}/{term}: ошибка {exc}")
                    continue
                for app in results:
                    stats["apps_seen"] += 1
                    rating = app.get("averageUserRating")
                    count = app.get("userRatingCount") or 0
                    released = parse_iso(app.get("currentVersionReleaseDate"))
                    age = (utcnow() - released).days if released else 0
                    if count < cfg.get("min_ratings", 20):
                        continue
                    # Игры и крупные бренды (сотни тысяч оценок, своя большая команда) — не наша аудитория
                    if app.get("primaryGenreName") in cfg.get("exclude_genres", ["Games"]):
                        continue
                    if count > cfg.get("max_ratings", 50000):
                        continue
                    low = rating is not None and rating < cfg.get("max_rating", 3.5)
                    stale = age >= cfg.get("stale_days", 365)
                    if not (low or stale):
                        continue
                    domain = domain_from_url(app.get("sellerUrl"))
                    if not domain:
                        continue
                    # Домен страны надёжнее, чем витрина App Store, где нашли приложение
                    country = country_from_domain(domain) or cc.upper()
                    company = upsert_company(db, domain, app.get("sellerName") or app.get("artistName"),
                                             country, "appstore")
                    if company is None:
                        continue
                    reviews = fetch_low_reviews(client, cc, app["trackId"]) if low else []
                    detail = {
                        "app": app.get("trackName"), "rating": rating, "ratings": count,
                        "version": app.get("version"), "last_update": app.get("currentVersionReleaseDate"),
                        "days_since_update": age, "genre": app.get("primaryGenreName"),
                        "store_country": cc, "low_reviews": reviews,
                    }
                    if low:
                        title = f"{app.get('trackName')}: рейтинг {rating:.1f} ({count} оценок)"
                        sig = add_signal(db, company, "app_low_rating", title, detail, app.get("trackViewUrl"),
                                         0.8 if rating < 3 else 0.65)
                    else:
                        title = f"{app.get('trackName')}: не обновлялось {age} дн."
                        sig = add_signal(db, company, "app_stale", title, detail, app.get("trackViewUrl"),
                                         0.6 if age > 730 else 0.5)
                    if sig:
                        stats["signals"] += 1
                db.commit()
    log(f"App Store: просмотрено {stats['apps_seen']} приложений, новых сигналов {stats['signals']}")
    return stats
