"""Отзывы Google Карт, жалобы Şikayetvar, реклама Meta и активность ЛПР в LinkedIn через Apify. Платно, поэтому
запускает человек, порциями.

Тексты отзывов и постов проверяем по ключевым словам (без AI) и сразу выбрасываем. Храним только темы, число, дату и
ссылку. Картинки и авторов не берём. Исключение: короткая вырезка из комментария самого ЛПР, если он написал по теме.
Ключ APIFY_TOKEN живёт в настройках сервера. Перед каждым шагом смотрим расход за месяц, у каждого запуска свой потолок.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import unquote

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns
from .collectors.common import add_signal
from .collectors.tr_logistics import GENERIC, fold
from .config import settings
from .models import KV, SIGNAL_LABELS, Company
from .utils import utcnow

API = "https://api.apify.com/v2"
PLACES, REVIEWS = "compass~crawler-google-places", "compass~google-maps-reviews-scraper"
COMMENTS, REACTIONS = "harvestapi~linkedin-profile-comments", "harvestapi~linkedin-profile-reactions"
SIKAYET, META = "tamgadev~sikayetvar-monitor", "automation-lab~facebook-ads-library"
BATCH, AGAIN_DAYS, WINDOW = 40, 30, 90                      # лидов за запуск; повтор не раньше; отзывы за сколько дней
KEEP = 0.3                                                  # столько долларов месячного лимита не трогаем
TOPICS = {
    "не отвечают": r"donus (yapm|yapilm|alam|yok)|ulasam|ulasilam|cevap (verm|alam|yok)|telefon\w* (acm|bakm|cevap)|"
                   r"no (reply|response|answer)|(not|never|n't) (respond|repl|answer)|не отвеча|не дозвон",
    "потеряли заказ или бронь": r"kayboldu|kaybol(mus|an)|kaybett|kayit (bulunam|yok)|rezervasyon\w* (yok|bulunam|gorunm|kayip)|"
                                r"siparis\w* (gelmedi|kayip|unut)|unuttular|lost (my|our)|потеряли",
    "путаница между сотрудниками": r"muhatap (bulam|yok)|herkes (farkli|baska)|birbirinden haber|her (arad|sord)\w+ (farkli|baska)|"
                                   r"oyala|different (answer|person)|разное говор",
    "задержки": r"gecik(ti|me|iyor|mis)|gunlerdir|haftalardir|aylardir|zamaninda (gelm|teslim ed)|delay|задерж",
}

LI_BATCH, LI_ITEMS, EXCERPT = 25, 10, 140                   # ЛПР за запуск; комментариев и лайков на каждого; длина вырезки
THEMES = {                                                  # о чём пост: только то, что мы продаём
    "ERP, CRM и учёт": r"\b(erp|crm|wms|tms|sap|hubspot|salesforce)\b",
    "автоматизация": r"otomasyon|otomatiklestir|\brpa\b|automation|automat(e|ing)|автоматизац",
    "цифровизация": r"dijital ?donusum|dijitalles|digital transformation|digiti[sz]|цифровизац|цифров\w+ трансформ",
    "порядок в процессах": r"(is )?surec\w* (iyiles|yonet|optim)|operasyonel verimlilik|process (improv|optim)|operational efficiency|оптимизац\w+ процесс",
    "AI в работе": r"(yapay zeka|artificial intelligence|\bai\b).{0,150}(surec|operasyon|verimlilik|process|operation|workflow)",
}
RIVALS = re.compile(r"\b(logo yazilim|mikro yazilim|nebim|uyumsoft|workcube|netsis|canias|ias|uipath|parasut|bizimhesap|dia yazilim|odoo|zoho)\b")


class ApifyError(RuntimeError):
    pass


def ready() -> bool:
    return bool(settings.apify_token)


def _call(method: str, path: str, **kw):
    try:
        r = httpx.request(method, API + path, headers={"Authorization": f"Bearer {settings.apify_token}"}, timeout=90, **kw)
    except httpx.HTTPError as exc:
        raise ApifyError(f"Apify не ответил: {type(exc).__name__}") from None
    if r.status_code == 401:
        raise ApifyError("Apify не принял токен: проверьте APIFY_TOKEN в Render")
    if r.status_code in (402, 403):
        raise ApifyError("Apify отказал: закончился лимит тарифа или у токена нет прав")
    if r.status_code >= 400:
        raise ApifyError(f"Apify ответил ошибкой {r.status_code}")
    return r.json()


def budget() -> dict:
    """Сколько потрачено за месяц и где остановимся: лимит аккаунта или APIFY_MONTH_USD, что меньше."""
    d = _call("GET", "/users/me/limits")["data"]
    spent = float((d.get("current") or {}).get("monthlyUsageUsd") or 0)
    cap = min(float((d.get("limits") or {}).get("maxMonthlyUsageUsd") or 5), settings.apify_month_usd)
    return {"spent": round(spent, 2), "cap": cap, "left": round(cap - spent, 2)}


def actor(name: str, body: dict, usd: float, minutes: int = 12, fields: str = "") -> list[dict]:
    """Запускает скрапер с потолком цены, ждёт и отдаёт строки. Не успел — останавливаем, чтобы не платить дальше."""
    run = _call("POST", f"/acts/{name}/runs", params={"maxTotalChargeUsd": usd, "timeout": minutes * 60}, json=body)["data"]
    end = time.time() + minutes * 60 + 60
    try:
        while run["status"] in ("READY", "RUNNING", "TIMING-OUT", "ABORTING"):
            if time.time() > end:
                raise ApifyError("Скрапер не успел")
            run = _call("GET", f"/actor-runs/{run['id']}", params={"waitForFinish": 30})["data"]
    except ApifyError:
        try:
            _call("POST", f"/actor-runs/{run['id']}/abort")
        except ApifyError:
            pass
        raise
    if run["status"] != "SUCCEEDED":
        raise ApifyError(f"Скрапер {name.split('~')[1]} закончился статусом {run['status']}")
    return _call("GET", f"/datasets/{run['defaultDatasetId']}/items", params={"clean": "true", "limit": 5000, **({"fields": fields} if fields else {})})


def topics(text: str) -> list[str]:
    t = fold(text)
    return [k for k, pat in TOPICS.items() if re.search(pat, t)]


def host(url: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", (url or "").lower()).split("/")[0].split("?")[0]


def summary(rows: list[tuple[str, str]], total: int, url: str) -> dict:
    """rows — (дата, текст) плохих отзывов. Храним только вывод."""
    hits = [(d, t) for d, txt in rows if (t := topics(txt))]
    names = [k for k in TOPICS if any(k in t for _, t in hits)]
    out = {"v": len(hits) >= 2, "n": total, "bad": len(rows), "hits": len(hits), "topics": names, "url": url}
    if hits:
        out["last"] = max(d for d, _ in hits)
    return out


def google(jobs: list[dict]) -> dict[int, dict]:
    """Находим место на карте, сверяем его сайт с доменом лида, потом берём отзывы за 3 месяца."""
    out, places = {}, {j["id"]: {"id": j["place"], "url": j["place_url"], "n": 1} for j in jobs if j["place"]}
    ask = {f"{j['name']} {j['city']}".strip(): j for j in jobs if not j["place"]}
    if ask:
        for r in actor(PLACES, {"searchStringsArray": list(ask), "maxCrawledPlacesPerSearch": 1, "countryCode": "tr", "language": "tr"}, 0.5):
            j = ask.get(r.get("searchString"))
            h = host(r.get("website"))
            if j and r.get("placeId") and h and (h == j["domain"] or h.endswith("." + j["domain"])):
                places[j["id"]] = {"id": r["placeId"], "url": r.get("url"), "n": r.get("reviewsCount") or 0}
    for j in jobs:
        if j["id"] not in places:
            out[j["id"]] = {"v": None, "none": True}         # места нет или на карте другой сайт: чужие отзывы не берём
    with_reviews = {p["id"]: cid for cid, p in places.items() if p["n"]}
    found: dict[int, list] = {}
    if with_reviews:
        for r in actor(REVIEWS, {"placeIds": list(with_reviews), "maxReviews": 20, "reviewsSort": "newest", "language": "tr",
                                 "reviewsStartDate": f"{WINDOW} days", "reviewsOrigin": "google", "personalData": False}, 0.5, fields="placeId,publishedAtDate,stars,text"):
            if r.get("placeId") in with_reviews and r.get("publishedAtDate"):
                found.setdefault(with_reviews[r["placeId"]], []).append(r)
    for cid, p in places.items():
        rows = found.get(cid, [])
        bad = [(r["publishedAtDate"][:10], r.get("text") or "") for r in rows if (r.get("stars") or 5) <= 3]
        out[cid] = {**summary(bad, len(rows), p["url"]), "place": p["id"]}
    return out


def brand(name: str, domain: str) -> str | None:
    """Страница бренда на Şikayetvar. Берём, только если имя совпадает с доменом: иначе легко взять чужие жалобы."""
    root, words = re.sub(r"[^a-z0-9]", "", domain.split(".")[0]), re.findall(r"[a-z0-9]+", fold(name))
    for n in range(1, min(4, len(words)) + 1):
        if "".join(words[:n]) == root and len(root) >= 5 and not all(w in GENERIC for w in words[:n]):
            return "-".join(words[:n])
    return None


def sikayetvar(jobs: list[dict]) -> dict[int, dict]:
    out, slugs = {}, {}
    for j in jobs:
        slug = brand(j["name"], j["domain"])
        if slug and slug not in slugs:
            slugs[slug] = j["id"]
        else:
            out[j["id"]] = {"v": None, "none": True}
    if not slugs:
        return out
    found: dict[int, list] = {}
    for r in actor(SIKAYET, {"brands": list(slugs), "sinceHours": WINDOW * 24, "maxComplaints": 150, "maxPagesPerBrand": 1,
                                 "weeklyDigest": False}, 0.35, fields="brand,title,body,createdAt,brandResponseHours"):
        if r.get("brand") in slugs and r.get("createdAt"):
            found.setdefault(slugs[r["brand"]], []).append(r)
    for slug, cid in slugs.items():
        rows = found.get(cid, [])
        out[cid] = summary([(r["createdAt"][:10], f"{r.get('title') or ''} {r.get('body') or ''}") for r in rows], len(rows),
                           f"https://www.sikayetvar.com/{slug}")
        slow = [float(r["brandResponseHours"]) for r in rows if r.get("brandResponseHours") is not None]
        if slow:
            out[cid]["reply_h"] = round(sorted(slow)[len(slow) // 2])
    return out


def meta(job: dict) -> dict:
    """Живые объявления страницы Facebook или профиля Instagram. Отдельный запуск на лида, чтобы не спутать страницы."""
    page = job["socials"].get("facebook") or job["socials"].get("instagram")
    if not page:
        return {}
    got = actor(META, {"pageUrls": [page], "country": "ALL", "activeStatus": "active", "maxAds": 10}, 0.02, 5, "adArchiveId,isActive,startDate")
    if got and not any(r.get("adArchiveId") for r in got):
        raise ApifyError("страница не открылась")           # строка с ошибкой, а не ответ «рекламы нет»
    rows = [r for r in got if r.get("isActive")]
    starts = [r["startDate"][:10] for r in rows if r.get("startDate")]
    days = (utcnow() - datetime.strptime(min(starts), "%Y-%m-%d")).days if starts else 0
    return {"v": bool(rows), "live": len(rows), "days": days}


def person(url: str) -> str:
    m = re.search(r"linkedin\.com/in/([^/?#]+)", url or "")
    return unquote(m[1]).lower() if m else ""


def profile(company: Company) -> str:
    """Личная страница ЛПР. Страницы компаний и ссылки на поиск не подходят."""
    return next((x["value"] for x in campaigns.data(company).get("contacts") or []
                 if x.get("kind") == "linkedin" and x.get("level") == "lpr" and person(x.get("value") or "")), "")


def themes(text: str) -> list[str]:
    t = fold(text)
    return [k for k, pat in THEMES.items() if re.search(pat, t)]


def activity(comments: list[dict], likes: list[dict]) -> dict:
    """Комментарии и лайки одного ЛПР. Пост читаем только ради темы, сам текст никуда не сохраняем."""
    hits = []
    for kind, rows in (("comment", comments), ("like", likes)):
        for r in rows:
            post = r.get("post") or {}
            own = themes(r.get("commentary") or "") if kind == "comment" else []
            found = own or themes(post.get("content") or "")
            rival = bool(RIVALS.search(fold((post.get("author") or {}).get("name"))))
            when = str(r.get("createdAt") or (post.get("postedAt") or {}).get("date") or "")[:10]
            if (found or rival) and when:
                hits.append({"kind": kind, "themes": found, "rival": rival, "at": when, "url": post.get("linkedinUrl") or r.get("linkedinUrl"),
                             "said": " ".join(r["commentary"].split())[:EXCERPT] if own else ""})
    out = {"v": bool(hits), "seen": len(comments) + len(likes)}
    if hits:
        best = max(hits, key=lambda h: (h["kind"] == "comment", bool(h["said"]), h["at"]))
        out.update(comments=sum(h["kind"] == "comment" for h in hits), likes=sum(h["kind"] == "like" for h in hits),
                   themes=[k for k in THEMES if any(k in h["themes"] for h in hits)], rival=any(h["rival"] for h in hits),
                   last=max(h["at"] for h in hits), url=best["url"], said=best["said"])
    return out


def li_queue(db: Session) -> list[Company]:
    edge = f"{utcnow() - timedelta(days=AGAIN_DAYS):%Y-%m-%d}"
    rows = db.scalars(select(Company).where(Company.campaign.isnot(None), Company.status.in_(campaigns.TODO))
                      .order_by(Company.score.desc(), Company.id))
    return [c for c in rows if campaigns.get(c.campaign) and profile(c)
            and ((campaigns.data(c).get("facts") or {}).get("talk") or {}).get("at", "") < edge]


def run_linkedin(db: Session, log=print) -> dict:
    if not ready():
        log("Нет APIFY_TOKEN: добавьте его в Render → Environment")
        return {"checked": 0}
    todo = {person(profile(c)): (c.id, profile(c)) for c in li_queue(db)[:LI_BATCH]}
    before, need = budget(), round(len(todo) * LI_ITEMS * .004 + .02, 2)
    db.commit()
    if not todo:
        log("Нет лидов с личной страницей ЛПР в LinkedIn")
        return {"checked": 0}
    if before["left"] - KEEP < need:
        raise ApifyError(f"Остановились у лимита: осталось ${max(before['left'] - KEEP, 0):.2f}, нужно до ${need:.2f}")
    rows = {}
    for name, extra in ((COMMENTS, "commentary,createdAt,linkedinUrl,actor,post"), (REACTIONS, "createdAt,linkedinUrl,actor,post")):
        rows[name] = actor(name, {"profiles": [u for _, u in todo.values()], "maxItems": LI_ITEMS, "postedLimit": "3months"},
                           round(need / 2, 2), fields=extra)
    got = 0
    for slug, (cid, _) in todo.items():
        mine = [[r for r in rows[n] if person((r.get("actor") or {}).get("linkedinUrl")) == slug] for n in (COMMENTS, REACTIONS)]
        fact = activity(*mine)
        got += fact["v"]
        save(db, cid, {"talk": fact})
    out = {"at": f"{utcnow():%d.%m.%Y}", "checked": len(todo), "found": got}
    db.merge(KV(key="apify_linkedin", value=out))
    db.commit()
    log(f"Проверено ЛПР: {len(todo)}, реагируют на нашу тему: {got}")
    return out


def queue(db: Session) -> list[Company]:
    """Кого ещё не проверяли: сильные вперёд, по очереди из каждой кампании."""
    edge = f"{utcnow() - timedelta(days=AGAIN_DAYS):%Y-%m-%d}"
    by: dict[str, list] = {}
    for c in db.scalars(select(Company).where(Company.campaign.isnot(None), Company.status.in_(campaigns.TODO))
                        .order_by(Company.score.desc(), Company.id)):
        if campaigns.get(c.campaign) and (campaigns.data(c).get("paid_at") or "") < edge:
            by.setdefault(c.campaign, []).append(c)
    ranked = [(i, -(c.score or 0), c.id, c) for rows in by.values() for i, c in enumerate(rows)]
    return [x[-1] for x in sorted(ranked, key=lambda x: x[:3])]


def save(db: Session, cid: int, out: dict) -> None:
    c = db.get(Company, cid, populate_existing=True)
    if c is None or not campaigns.get(c.campaign):
        return
    camp, day = dict(campaigns.data(c)), f"{utcnow():%Y-%m-%d}"
    have = dict(camp.get("facts") or {})
    for key, fact in out.items():
        have[key] = {**fact, "at": day, "src": "apify", "paid_at": day}
    c.audit = {**(c.audit or {}), "camp": {**camp, "facts": have}}
    for key in ("reviews", "sikayet"):
        if key not in out:
            continue
        for s in [s for s in c.signals if s.type == "ops_complaints" and (s.detail or {}).get("by") == key]:
            db.delete(s)
        db.flush()
        f = out[key]
        if f.get("v"):
            add_signal(db, c, "ops_complaints", SIGNAL_LABELS["ops_complaints"],
                       {"verified": True, "source_kind": "origin", "by": key,
                        "quote_ru": f"За 3 месяца похожих жалоб: {f['hits']}. Темы: {', '.join(f['topics'])}"},
                       f["url"], 0.9, datetime.strptime(f["last"], "%Y-%m-%d"))
    if "talk" in out:
        for s in [s for s in c.signals if s.type in ("topic_engaged", "competitor_engaged") and (s.detail or {}).get("by") == "linkedin"]:
            db.delete(s)
        db.flush()
        f = out["talk"]
        if f.get("v"):
            kind = "competitor_engaged" if f["rival"] else "topic_engaged"
            text = f"По теме: комментариев {f['comments']}, лайков {f['likes']}." + (f" О чём: {', '.join(f['themes'])}." if f["themes"] else "") \
                + (f" ЛПР написал: «{f['said']}»" if f["said"] else "")
            add_signal(db, c, kind, SIGNAL_LABELS[kind], {"verified": True, "source_kind": "origin", "by": "linkedin", "quote_ru": text,
                                                          "comments": f["comments"], "likes": f["likes"]},
                       f["url"], 0.4, datetime.strptime(f["last"], "%Y-%m-%d"))
    db.flush()
    db.refresh(c, ["signals"])
    campaigns.apply(c)
    db.commit()


def status(db: Session) -> dict:
    row, li = db.get(KV, "apify_last"), db.get(KV, "apify_linkedin")
    return {"ready": ready(), "left": len(queue(db)), "last": (row.value if row else None) or None,
            "li_left": len(li_queue(db)), "li_last": (li.value if li else None) or None}


def run(db: Session, log=print, limit: int = BATCH) -> dict:
    if not ready():
        log("Нет APIFY_TOKEN: добавьте его в Render → Environment")
        return {"checked": 0}
    before, todo = budget(), queue(db)[:limit]
    log(f"Apify: потрачено за месяц ${before['spent']:.2f}, остановимся на ${before['cap']:.2f}")
    jobs = []
    for c in todo:
        d = campaigns.data(c)
        f = (d.get("facts") or {}).get("reviews") or {}
        jobs.append({"id": c.id, "name": c.name or c.domain, "domain": c.domain, "city": d.get("city") or "", "socials": d.get("socials") or {},
                     "place": f.get("place"), "place_url": f.get("url")})
    db.commit()                                             # не держим соединение с базой, пока ждём
    res, errors = {j["id"]: {} for j in jobs}, []

    def step(title, need, fn):
        try:
            left = budget()["left"] - KEEP
            if left < need:
                raise ApifyError(f"остановились у лимита: осталось ${max(left, 0):.2f}, нужно до ${need:.2f}")
            fn()
            log(f"{title}: готово")
        except ApifyError as exc:
            errors.append(f"{title}: {exc}")
            log(errors[-1])

    def put(key, rows):
        for cid, fact in rows.items():
            res[cid][key] = fact
            save(db, cid, {key: fact})

    def ads():
        failed = []

        def one(j):
            try:
                return meta(j)
            except ApifyError as exc:
                failed.append(str(exc))
                return {}
        with ThreadPoolExecutor(4) as pool:
            put("ads_meta", {j["id"]: f for j, f in zip(jobs, pool.map(one, jobs)) if f})
        if failed:
            errors.append(f"Реклама Meta: не проверено {len(failed)} ({failed[0]})")
            log(errors[-1])
    if jobs:
        step("Отзывы Google", 1.0, lambda: put("reviews", google(jobs)))
        step("Şikayetvar", 0.35, lambda: put("sikayet", sikayetvar(jobs)))
        step("Реклама Meta", 0.02 * sum(1 for j in jobs if j["socials"].get("facebook") or j["socials"].get("instagram")), ads)
    if not any(e.startswith("Отзывы Google") for e in errors):   # сорвались отзывы — лиды остаются в очереди
        for cid in res:
            c = db.get(Company, cid, populate_existing=True)
            if c is not None:
                c.audit = {**(c.audit or {}), "camp": {**campaigns.data(c), "paid_at": f"{utcnow():%Y-%m-%d}"}}
        db.commit()
    count = lambda key, test: sum(1 for r in res.values() if key in r and test(r[key]))
    try:
        spent = round(max(0, budget()["spent"] - before["spent"]), 2)
    except ApifyError:
        spent = None
    out = {"at": f"{utcnow():%d.%m.%Y}", "checked": len(jobs), "places": count("reviews", lambda f: f.get("place")),
           "with_reviews": count("reviews", lambda f: f.get("n")), "brands": count("sikayet", lambda f: f.get("n")),
           "complaints": sum(1 for r in res.values() if (r.get("reviews") or {}).get("v") or (r.get("sikayet") or {}).get("v")),
           "ads": count("ads_meta", lambda f: f["v"]), "ads_checked": count("ads_meta", lambda f: True), "spent": spent, "errors": errors}
    db.merge(KV(key="apify_last", value=out))
    db.commit()
    log(f"Проверено {len(jobs)}: нашли на карте {out['places']}, с отзывами {out['with_reviews']}, с жалобами {out['complaints']}, с рекламой Meta {out['ads']}")
    return out
