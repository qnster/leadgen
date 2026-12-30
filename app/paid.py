"""Отзывы Google Карт, жалобы Şikayetvar, реклама Meta и активность ЛПР в LinkedIn через Apify. Платно, поэтому
запускает человек, порциями.

Тексты проверяем по ключевым словам, без AI. Из отзывов и жалоб храним до 4 главных с текстом и ссылкой, из постов —
только тему, число реакций и ссылку плюс короткую вырезку, если сам ЛПР написал по теме. Имён авторов и картинок не берём.
Ключ APIFY_TOKEN живёт в настройках сервера. Перед каждым шагом смотрим расход за месяц, у каждого запуска свой потолок.
"""
from contextvars import ContextVar
import hashlib
import re
import time
from datetime import datetime, timedelta
from urllib.parse import unquote

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from . import campaigns
from .collectors.common import add_signal
from .collectors.tr_logistics import GENERIC, fold
from .config import settings
from .listing import HEAVY
from .models import KV, SIGNAL_LABELS, Company, LeadNote, NoteText
from .utils import utcnow

API = "https://api.apify.com/v2"
PLACES, REVIEWS = "compass~crawler-google-places", "compass~google-maps-reviews-scraper"
COMMENTS, REACTIONS = "harvestapi~linkedin-profile-comments", "harvestapi~linkedin-profile-reactions"
SIKAYET, META = "tamgadev~sikayetvar-monitor", "automation-lab~facebook-ads-library"
BATCH, AGAIN_DAYS, WINDOW = 40, 30, 90                      # лидов в порции; повтор не раньше; жалобы за сколько дней дают сигнал
YEAR_REVIEWS = 8                                           # отзывов на лида за год
SHAPE = {"reviews": 2, "sikayet": 3}                        # версия данных: подняли — спросим заново
LEAD_USD = 0.014                                            # самое большее на одного лида
KEEP = 0.3                                                  # столько долларов месячного лимита не трогаем
TOPICS = {
    "не отвечают": r"donus (yapm|yapilm|alam|yok)|ulasam|ulasilam|cevap (verm|alam|yok)|telefon\w* (acm|bakm|cevap)|"
                   r"no (reply|response|answer)|(not|never|n't) (respond|repl|answer)|не отвеча|не дозвон|никто не (подош|обращ|ответ|реагир)|игнорир",
    "потеряли заказ или бронь": r"kayboldu|kaybol(mus|an)|kaybett|kayit (bulunam|yok)|rezervasyon\w* (yok|bulunam|gorunm|kayip)|"
                                r"siparis\w* (gelmedi|kayip|unut)|unuttular|lost (my|our)|потеряли|(брон|резерв)[^.!?]{0,60}(отменил|не наш|не подтверд|аннулир|пропал)",
    "путаница между сотрудниками": r"muhatap (bulam|yok)|herkes (farkli|baska)|birbirinden haber|her (arad|sord)\w+ (farkli|baska)|"
                                   r"oyala|different (answer|person)|разное говор",
    "задержки": r"gecik(ti|me|iyor|mis)|gunlerdir|haftalardir|aylardir|zamaninda (gelm|teslim ed)|delay|задерж|(жда[лт]|прожда|просидел|ожида)[^.!?]{0,40}\d+ ?(час|мин)|жда[лт][^.!?]{0,20}(полчаса|часами)",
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

MINOR = {                                                   # на сигнал не влияют, но видны в выводах
    "цена и доплаты": r"\b(fiyat|pahali|ucret|kazik|para iade|iade)\w*|expensive|overpriced|refund",
    "грубость или безразличие": r"\b(kaba|saygisiz|ilgisiz|terbiyesiz|umursam|azarl)\w*|rude|unprofessional",
    "качество, чистота или порча": r"\b(hasar|kirik|kirdi|bozuk|kalitesiz|kirli|pislik|berbat)\w*|damaged|dirty|broken",
}

class ApifyError(RuntimeError):
    pass


district_token = ContextVar("district_token",default=None)

def ready() -> bool:
    return bool(settings.apify_token)


def _call(method: str, path: str, **kw):
    try:
        r = httpx.request(method, API + path, headers={"Authorization": f"Bearer {district_token.get() or settings.apify_token}"}, timeout=90, **kw)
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
    cap = min(float((d.get("limits") or {}).get("maxMonthlyUsageUsd") or (0 if district_token.get() else 5)), settings.apify_month_usd)
    return {"spent": round(spent, 2), "cap": cap, "left": round(cap - spent, 2)}


def actor(name: str, body: dict, usd: float, minutes: int = 12, fields: str = "", partial: bool = False) -> list[dict]:
    """Запускает скрапер с потолком цены, ждёт и отдаёт строки. Не успел — останавливаем, чтобы не платить дальше."""
    run = _call("POST", f"/acts/{name}/runs", params={"maxTotalChargeUsd": usd, "timeout": minutes * 60}, json=body)["data"]
    end = time.time() + minutes * 60 + 60
    try:
        while run["status"] in ("READY", "RUNNING", "TIMING-OUT", "ABORTING"):
            if time.time() > end:
                if partial:
                    run = _call("POST", f"/actor-runs/{run['id']}/abort")["data"]
                    break
                raise ApifyError("Скрапер не успел")
            run = _call("GET", f"/actor-runs/{run['id']}", params={"waitForFinish": 30})["data"]
    except ApifyError:
        try:
            _call("POST", f"/actor-runs/{run['id']}/abort")
        except ApifyError:
            pass
        raise
    if run["status"] != "SUCCEEDED" and not (partial and run["status"] in ("TIMED-OUT", "ABORTING", "ABORTED")):   # собранное уже оплачено: забираем
        raise ApifyError(f"Скрапер {name.split('~')[1]} закончился статусом {run['status']}")
    return _call("GET", f"/datasets/{run['defaultDatasetId']}/items", params={"clean": "true", "limit": 5000, **({"fields": fields} if fields else {})})


SOURCES = {"reviews": "Google", "sikayet": "Şikayetvar"}


def topics(text: str) -> list[str]:
    t = fold(text)
    return [k for k, pat in TOPICS.items() if re.search(pat, t)]


def host(url: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", (url or "").lower()).split("/")[0].split("?")[0]


def also(text: str) -> list[str]:
    t = fold(text)
    return [k for k, pat in MINOR.items() if re.search(pat, t)]


def tidy(text: str, size: int = 400) -> str:
    """Текст для карточки: одной строкой, без телефонов и почты, не длиннее size."""
    t = re.sub(r"\S+@\S+|\+?\d[\d\s().-]{8,}\d", "…", " ".join(re.sub(r"<[^>]{1,40}>", " ", text or "").split()))
    return t if len(t) <= size else t[:size].rsplit(" ", 1)[0] + "…"


def summary(rows: list[dict], url: str) -> dict:
    """rows — {at, text, ru, stars, url}; у жалоб stars = 1. Сигнал дают две похожие жалобы за 90 дней."""
    edge = f"{utcnow() - timedelta(days=WINDOW):%Y-%m-%d}"
    bad = [r for r in rows if r["stars"] <= 3]
    for r in bad:
        said = f"{r['text']} . {r.get('ru') or ''}"              # Google переводит отзыв на русский: ловим жалобы на любом языке
        r["topics"], r["also"] = topics(said), also(said)
    hits = [r for r in bad if r["topics"] and r["at"] >= edge]
    count = {k: sum(k in r["topics"] + r["also"] for r in bad) for k in (*TOPICS, *MINOR)}
    out = {"v": len(hits) >= 2, "n": len(rows), "bad": len(bad), "hits": len(hits), "url": url,
           "topics": [k for k in TOPICS if any(k in r["topics"] for r in hits)], "about": {k: n for k, n in count.items() if n},
           "pos": sum(r["stars"] >= 4 for r in rows), "neg": sum(r["stars"] <= 2 for r in rows)}
    if rows:
        out["avg"] = round(sum(r["stars"] for r in rows) / len(rows), 1)
    if hits:
        out["last"] = max(r["at"] for r in hits)
    said = [r for r in rows if len((r["text"] or "").strip()) >= 15]
    out["to_notes"] = [r for r in said if r["stars"] <= 3]     # save() переложит в заметки, в карточке останутся только главные
    best = sorted(said, key=lambda r: (bool(r.get("topics")), r["stars"] <= 3, r["at"]), reverse=True)
    best = [r for r in best if r["stars"] <= 3][:3] or best[:1]            # жалоб нет — один свежий отзыв
    out["items"] = [{"text": tidy(r["text"]), "ru": tidy(r.get("ru")), "at": r["at"], "stars": r["stars"], "url": r["url"] or url,
                     "topics": r.get("topics", []) + r.get("also", [])} for r in best]
    return out


def google(jobs: list[dict]) -> dict[int, dict]:
    """Находим место на карте, сверяем его сайт с доменом лида, потом берём отзывы за 3 месяца."""
    out, places = {}, {j["id"]: {"id": j["place"], "url": j["place_url"], "n": j.get("review_count")} for j in jobs if j["place"]}
    ask = {f"{j['name']} {j['city']}".strip(): j for j in jobs if not j["place"]}
    if ask:
        for r in actor(PLACES, {"searchStringsArray": list(ask), "maxCrawledPlacesPerSearch": 1, "countryCode": "tr", "language": "tr"}, 0.5):
            j = ask.get(r.get("searchString"))
            h = host(r.get("website"))
            if j and r.get("placeId") and h and (h == j["domain"] or h.endswith("." + j["domain"])):
                places[j["id"]] = {"id": r["placeId"], "url": r.get("url"), "n": r.get("reviewsCount") or 0}
    for j in jobs:
        if j["id"] not in places:
            out[j["id"]] = {"v": None, "none": True}   # места нет или на карте другой сайт: чужие отзывы не берём
    with_reviews = {p["id"]: cid for cid, p in places.items() if p["n"] is None or p["n"]}
    found: dict[int, list] = {}
    if with_reviews:
        for r in actor(REVIEWS, {"placeIds": list(with_reviews), "maxReviews": YEAR_REVIEWS, "reviewsSort": "newest", "language": "ru",
                                 "reviewsStartDate": "12 months", "reviewsOrigin": "google", "personalData": True},   # иначе нет ссылки на отзыв
                       round(.0006 * YEAR_REVIEWS * len(with_reviews) + .02, 2), fields="placeId,publishedAtDate,stars,text,textTranslated,reviewUrl"):   # авторов не скачиваем
            if r.get("placeId") in with_reviews and r.get("publishedAtDate"):
                found.setdefault(with_reviews[r["placeId"]], []).append(r)
    for cid, p in places.items():
        out[cid] = {**summary([{"at": r["publishedAtDate"][:10], "text": r.get("text") or "", "ru": r.get("textTranslated"),
                                "stars": r.get("stars") or 5, "url": r.get("reviewUrl")} for r in found.get(cid, [])], p["url"]), "place": p["id"], "review_count": p["n"]}
    return out


LEGAL = set("a s as ltd sti limited sirketi anonim san sanayi tic ticaret ve ic dis ihracat ithalat ihr ith inc llc co".split())


def brands(name: str, domain: str) -> list[str]:
    """Как компания может называться на Şikayetvar: имя, равное домену, и полное имя без «Ltd. Şti.».
    Одно слово, не равное домену, не берём: под ним легко окажется другая компания."""
    clean = fold(re.sub(r"\(.*?\)", " ", name)).replace("a.s.", " ").replace("&", " ")
    words, root = re.findall(r"[a-z0-9]+", clean), re.sub(r"[^a-z0-9]", "", domain.split(".")[0])
    out = []
    for n in range(1, min(4, len(words)) + 1):
        if "".join(words[:n]) == root and len(root) >= 4:
            out.append("-".join(words[:n]))
    full = [w for w in words if w not in LEGAL]
    if len(full) >= 2:
        out.append("-".join(full[:5]))
    return list(dict.fromkeys(out))


def ours(url: str, text: str, names: list[str]) -> bool:
    """Жалоба точно на эту компанию: лежит на её странице или называет её по имени.
    Если страницы нет, скрапер молча отдаёт поиск по слову: по «Volkan» приходили жалобы на автошколу и Instagram."""
    m = re.search(r"sikayetvar\.com/([^/?#]+)", url or "")
    page = m[1].lower() if m else ""
    if page and (page in names or "-" in page and len(page) >= 10 and any(n.startswith(page + "-") for n in names)):
        return True                                          # имя целиком или его начало: queenzz-guzellik
    said = " " + " ".join(re.findall(r"[a-z0-9]+", fold(text))) + " "
    pairs = {" ".join(n.split("-")[:2]) for n in names if "-" in n}
    return any(len(x) >= 10 and f" {x} " in said for x in pairs)


def sikayetvar(jobs: list[dict]) -> dict[int, dict]:
    out, slugs, mine = {}, {}, {}
    for j in jobs:
        names = [x for x in brands(j["name"], j["domain"]) if x not in slugs]
        slugs.update(dict.fromkeys(names, j["id"]))
        if names:
            mine[j["id"]] = names
        else:
            out[j["id"]] = {"v": None, "none": True}
    if not slugs:
        return out
    found: dict[int, list] = {}
    for r in actor(SIKAYET, {"brands": list(slugs), "sinceHours": 720, "maxComplaints": 60, "maxPagesPerBrand": 1,
                                 "weeklyDigest": False}, 0.15, fields="brand,title,body,createdAt,brandResponseHours,url"):
        if r.get("brand") in slugs and r.get("createdAt") \
                and ours(r.get("url"), f"{r.get('title') or ''}. {r.get('body') or ''}", mine[slugs[r["brand"]]]):
            found.setdefault(slugs[r["brand"]], []).append(r)
    for cid, names in mine.items():
        rows = found.get(cid, [])
        page = rows[0]["brand"] if rows else names[0]
        out[cid] = summary([{"at": r["createdAt"][:10], "text": f"{r.get('title') or ''}. {r.get('body') or ''}", "stars": 1,
                             "url": r.get("url")} for r in rows], f"https://www.sikayetvar.com/{page}")
        out[cid]["asked"] = names
        slow = [float(r["brandResponseHours"]) for r in rows if r.get("brandResponseHours") is not None]
        if slow:
            out[cid]["reply_h"] = round(sorted(slow)[len(slow) // 2])
    return out


def page_key(url: str) -> str:
    """Имя или номер страницы Facebook и Instagram из ссылки."""
    m = re.search(r"[?&]id=(\d+)", url or "") or re.search(r"(?:facebook|instagram|fb)\.com/(?:people/[^/]+/|p/|pg/)?([^/?#]+)", url or "", re.I)
    return unquote(m[1]).lower().rstrip("/") if m else ""


def meta(jobs: list[dict]) -> dict[int, dict]:
    """Живые объявления нескольких компаний за один запуск: так дешевле. Чьё объявление, узнаём по странице или сайту в ссылке."""
    pages = {j["id"]: j["socials"].get("facebook") or j["socials"].get("instagram") for j in jobs}
    got = actor(META, {"pageUrls": list(dict.fromkeys(pages.values())), "country": "ALL", "activeStatus": "active", "maxAds": 10},
                round(.01 + .006 * len(jobs), 3), 8, "adArchiveId,isActive,startDate,pageUrl,pageId,linkUrl,pageName")
    mine, lost = {j["id"]: [] for j in jobs}, False
    for r in got:
        if not r.get("adArchiveId"):
            lost = True                                      # строка с ошибкой: какая-то страница не открылась
            continue
        keys, link, name = {page_key(r.get("pageUrl")), str(r.get("pageId") or "")} - {""}, host(r.get("linkUrl")), fold(r.get("pageName"))
        fit = [j for j in jobs if page_key(pages[j["id"]]) in keys] or [j for j in jobs if link and (link == j["domain"] or link.endswith("." + j["domain"]))] \
            or [j for j in jobs if name and re.sub(r"[^a-z0-9]", "", name) == re.sub(r"[^a-z0-9]", "", page_key(pages[j["id"]]))]
        if len(jobs) == 1:
            fit = jobs                                       # спрашивали одну страницу, всё найденное — её
        if len(fit) == 1:
            mine[fit[0]["id"]].append(r)
        else:
            lost = True
    out = {}
    for j in jobs:
        rows = [r for r in mine[j["id"]] if r.get("isActive")]
        if not rows and lost:
            continue                                         # не знаем, чьё объявление: «рекламы нет» не пишем
        starts = [r["startDate"][:10] for r in rows if r.get("startDate")]
        out[j["id"]] = {"v": bool(rows), "live": len(rows), "days": (utcnow() - datetime.strptime(min(starts), "%Y-%m-%d")).days if starts else 0}
    return out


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
    rows = db.scalars(select(Company).where(*IN_WORK).options(*HEAVY)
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


def missing(c: Company) -> set[str]:
    """Чего о лиде ещё не спрашивали за последние 30 дней."""
    edge, d = f"{utcnow() - timedelta(days=AGAIN_DAYS):%Y-%m-%d}", campaigns.data(c)
    f, soc = d.get("facts") or {}, d.get("socials") or {}
    old = lambda k, x: x.get("r") != SHAPE[k] or x.get("at", "") < edge
    out = {k for k in SHAPE if old(k, f.get(k) or {})}
    if (soc.get("facebook") or soc.get("instagram")) and (d.get("paid_at") or "") < edge:
        out.add("ads_meta")
    return out


def queue(db: Session) -> list[Company]:
    """Кого ещё проверить: сильные вперёд, по очереди из каждой кампании."""
    by: dict[str, list] = {}
    for c in db.scalars(select(Company).where(*IN_WORK).options(*HEAVY)
                        .order_by(Company.score.desc(), Company.id)):
        if campaigns.get(c.campaign) and not c.domain.endswith(".unresolved") and missing(c):
            by.setdefault(c.campaign, []).append(c)
    ranked = [(i, -(c.score or 0), c.id, c) for rows in by.values() for i, c in enumerate(rows)]
    return [x[-1] for x in sorted(ranked, key=lambda x: x[:3])]


def add_notes(db: Session, c: Company, source: str, rows: list[dict]) -> int:
    """Плохие и средние отзывы лежат в заметках лида. Повторно ту же запись не добавляем. Авторов отзывов не пишем."""
    new = {}
    for r in rows:
        text = tidy(r["text"])
        uid = "api-" + hashlib.md5(f"{c.id}|{source}|{r['at']}|{text}".encode()).hexdigest()
        stars = " " + "★" * r["stars"] if source == "Google" else ""
        new[uid] = LeadNote(company_id=c.id, uid=uid, text=text, ru=tidy(r.get("ru")) or None, link=r.get("url"), source=source + stars,
                            created_at=datetime.strptime(r["at"], "%Y-%m-%d"))
    have = set(db.scalars(select(LeadNote.uid).where(LeadNote.uid.in_(new)))) if new else set()
    db.add_all(n for uid, n in new.items() if uid not in have)
    return len(new) - len(have)


def save(db: Session, cid: int, out: dict) -> None:
    c = db.get(Company, cid, populate_existing=True)
    if c is None or not campaigns.get(c.campaign):
        return
    out = {k: dict(v) for k, v in out.items()}
    for key, source in SOURCES.items():
        if key in out:
            add_notes(db, c, source, out[key].pop("to_notes", []))
    if (out.get("talk") or {}).get("said"):                  # комментарий самого ЛПР по нашей теме: с именем и ссылкой
        f = out["talk"]
        who = next((x.get("name") for x in campaigns.data(c).get("contacts") or [] if x.get("value") == profile(c)), "") or "ЛПР"
        add_notes(db, c, f"LinkedIn · {who}"[:80], [{"text": f["said"], "at": f["last"], "stars": 3, "url": f["url"]}])
    camp, day = dict(campaigns.data(c)), f"{utcnow():%Y-%m-%d}"
    have = dict(camp.get("facts") or {})
    for key, fact in out.items():
        have[key] = {**fact, "r": SHAPE.get(key), "at": day, "src": "apify", "paid_at": day}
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
                        "quote_ru": f"{'За 30 дней' if key == 'sikayet' else 'За 3 месяца'} похожих жалоб: {f['hits']}. Темы: {', '.join(f['topics'])}"},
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
    return {"ready": ready(), "left": _memo(db, "queue", IN_WORK, lambda: len(queue(db))), "last": (row.value if row else None) or None,
            "li_left": _memo(db, "li_queue", IN_WORK, lambda: len(li_queue(db))), "li_last": (li.value if li else None) or None}


TOTALS = ("checked", "places", "with_reviews", "brands", "complaints", "ads", "ads_checked")


def run(db: Session, log=print, limit: int = 1000, *, districts=False) -> dict:
    """Идёт порциями, пока не кончатся лиды или месячный лимит. Каждая порция сохраняется сразу."""
    if not ready():
        log("Нет APIFY_TOKEN: добавьте его в Render → Environment")
        return {"checked": 0}
    start, seen = budget(), set()
    log(f"Apify: потрачено за месяц ${start['spent']:.2f}, остановимся на ${start['cap']:.2f}")
    out = {**dict.fromkeys(TOTALS, 0), "at": f"{utcnow():%d.%m.%Y}", "spent": 0, "errors": []}
    def eligible():
        return [c for c in queue(db) if not districts or c.campaign in ("tr_finike", "tr_kumluca")]
    ask = [c for c in eligible() if "sikayet" in missing(c)][:limit]
    for part in [ask[i:i + BATCH] for i in range(0, len(ask), BATCH)] if len(ask) > BATCH else []:
        if budget()["left"] - KEEP < .2:                     # сначала жалобы по всем лидам: это дёшево и важнее всего
            break
        got = _batch(db, part, log, {"sikayet"})
        out["brands"] += got["brands"]
        out["complaints"] += got["complaints"]
        out["errors"] += [e for e in got["errors"] if e not in out["errors"]]
        _last(db, out)
        if got["errors"]:
            break
    while len(seen) < limit:
        todo = [c for c in eligible() if c.id not in seen]
        if not todo:
            break
        now = budget()
        out["spent"] = round(max(0, now["spent"] - start["spent"]), 2)
        size = min(BATCH, limit - len(seen), int((now["left"] - KEEP - .15) / LEAD_USD))
        if size < min(5, len(todo)):
            out["errors"].append(f"Остановились у лимита ${now['cap']:.0f} в месяц: не проверено лидов {len(todo)}")
            log(out["errors"][-1])
            break
        part = _batch(db, todo[:size], log)
        seen |= {c.id for c in todo[:size]}
        for k in TOTALS:
            out[k] += part[k]
        out["errors"] += [e for e in part["errors"] if e not in out["errors"]]
        _last(db, out)
        if part["stop"]:
            break
    try:
        out["spent"] = round(max(0, budget()["spent"] - start["spent"]), 2)
    except ApifyError:
        pass
    _last(db, out)
    log(f"Всего {out['checked']}: на карте {out['places']}, с отзывами {out['with_reviews']}, с жалобами {out['complaints']}, с рекламой Meta {out['ads']}")
    return out


def _last(db: Session, out: dict) -> None:
    db.merge(KV(key="apify_last", value=dict(out)))
    db.commit()


def _batch(db: Session, todo: list[Company], log, only: set | None = None) -> dict:
    jobs = []
    for c in todo:
        d = campaigns.data(c)
        f = (d.get("facts") or {}).get("reviews") or {}
        jobs.append({"id": c.id, "name": c.name or c.domain, "domain": c.domain, "city": d.get("city") or "", "socials": d.get("socials") or {},
                     "place": f.get("place"), "place_url": f.get("url"), "review_count": f.get("review_count"), "need": missing(c) & only if only else missing(c)})
    db.commit()                                             # не держим соединение с базой, пока ждём
    res, errors, stop = {j["id"]: {} for j in jobs}, [], False
    pick = lambda key: [j for j in jobs if key in j["need"]]

    def put(key, rows):
        for cid, fact in rows.items():
            res[cid][key] = fact
            save(db, cid, {key: fact})
    for title, key, fn in (("Отзывы Google", "reviews", google), ("Şikayetvar", "sikayet", sikayetvar)):
        try:
            if pick(key):
                put(key, fn(pick(key)))
        except ApifyError as exc:
            errors.append(f"{title}: {exc}")
            log(errors[-1])
            stop = stop or key == "reviews"                  # без главного источника дальше не тратим
    want, unknown = pick("ads_meta"), 0
    size = 1 if not pick("reviews") else 10                 # остались только спорные — спрашиваем по одной
    known = set()
    for part in [want[i:i + size] for i in range(0, len(want), size)]:
        try:
            found = meta(part)
            put("ads_meta", found)
            known |= set(found) if size > 1 else {j["id"] for j in part}
            unknown += len(part) - len(found)
        except ApifyError as exc:
            unknown += len(part)
            errors.append(f"Реклама Meta: {exc}")
            log(errors[-1])
    if unknown:
        log(f"Реклама Meta: не удалось узнать у {unknown}")
    for j in (j for j in want if j["id"] in known):          # остальных спросим в следующий запуск
        c = db.get(Company, j["id"], populate_existing=True)
        if c is not None:
            c.audit = {**(c.audit or {}), "camp": {**campaigns.data(c), "paid_at": f"{utcnow():%Y-%m-%d}"}}
    db.commit()
    count = lambda key, test: sum(1 for r in res.values() if key in r and test(r[key]))
    out = {"checked": len(jobs), "places": count("reviews", lambda f: f.get("place")), "with_reviews": count("reviews", lambda f: f.get("n")),
           "brands": count("sikayet", lambda f: f.get("n")),
           "complaints": sum(1 for r in res.values() if (r.get("reviews") or {}).get("v") or (r.get("sikayet") or {}).get("v")),
           "ads": count("ads_meta", lambda f: f["v"]), "ads_checked": count("ads_meta", lambda f: True), "errors": errors, "stop": stop}
    log(f"Жалобы Şikayetvar, лидов {len(jobs)}: страниц с жалобами {out['brands']}" if only else f"Порция {len(jobs)}: " + ", ".join(f"{k} {out[k]}" for k in TOTALS[1:]))
    return out


def refill(db: Session, log=print) -> dict:
    """Жалобы из уже оплаченных запусков за неделю переносит в заметки. Скраперы не запускает, денег не тратит."""
    if not ready():
        return {"notes": 0}
    cs = [c for c in db.scalars(select(Company).where(Company.campaign.isnot(None)).options(*HEAVY)) if campaigns.get(c.campaign)]
    place, page = {}, {}
    for c in cs:
        f = campaigns.data(c).get("facts") or {}
        if (f.get("reviews") or {}).get("place"):
            place[f["reviews"]["place"]] = c
        for x in (f.get("sikayet") or {}).get("asked") or []:
            page.setdefault(x, c)
    edge, n = f"{utcnow() - timedelta(days=7):%Y-%m-%d}", 0
    theirs: dict[int, dict] = {}                             # все жалобы Şikayetvar по лидам: {лид: {ссылка: жалоба}}
    for name, key, fields in ((REVIEWS, "reviews", "placeId,publishedAtDate,stars,text,textTranslated,reviewUrl"),
                              (SIKAYET, "sikayet", "brand,title,body,createdAt,url")):
        for run_ in _call("GET", f"/acts/{name}/runs", params={"desc": "true", "limit": 60})["data"]["items"]:
            if run_["status"] != "SUCCEEDED" or run_["startedAt"][:10] < edge:
                continue
            by: dict = {}
            for r in _call("GET", f"/datasets/{run_['defaultDatasetId']}/items", params={"clean": "true", "limit": 5000, "fields": fields}):
                c = place.get(r.get("placeId")) if key == "reviews" else page.get(r.get("brand"))
                at, stars = str(r.get("publishedAtDate") or r.get("createdAt") or "")[:10], r.get("stars") or (5 if key == "reviews" else 1)
                text = r.get("text") or "" if key == "reviews" else f"{r.get('title') or ''}. {r.get('body') or ''}"
                if c is not None and at and key == "sikayet":
                    asked = campaigns.data(c)["facts"]["sikayet"]["asked"]
                    mine = ours(r.get("url"), text, asked)
                    theirs.setdefault(c.id, {})[r.get("url")] = {"at": at, "text": text, "stars": 1, "url": r.get("url"), "ours": mine}
                    if not mine:
                        continue
                if c is not None and at and stars <= 3 and len(text.strip()) >= 15 and (key != "reviews" or r.get("reviewUrl")):
                    by.setdefault(c, []).append({"text": text, "ru": r.get("textTranslated"), "at": at, "stars": stars, "url": r.get("reviewUrl") or r.get("url")})
            for c, rows in by.items():
                n += add_notes(db, c, SOURCES[key], rows)
            db.commit()
    log(f"Жалоб добавлено в заметки: {n}")
    return {"notes": n, "cleaned": clean(db, theirs, log)}


def clean(db: Session, theirs: dict[int, dict], log) -> int:
    """Убирает у лидов чужие жалобы Şikayetvar и пересчитывает сигнал и силу. Заметки сотрудников не трогает."""
    fixed = 0
    for cid, rows in theirs.items():
        c = db.get(Company, cid)
        old = (campaigns.data(c).get("facts") or {}).get("sikayet") or {}
        good = [r for r in rows.values() if r["ours"]]
        if len(good) == len(rows) and (old.get("n") or 0) >= len(good):
            continue
        keep = {r["url"] for r in good}
        bad = db.scalars(select(LeadNote).where(LeadNote.company_id == cid, LeadNote.source == SOURCES["sikayet"], LeadNote.user_id.is_(None),
                                                LeadNote.uid.like("api-%"), LeadNote.link.not_in(keep))).all()
        for n in bad:
            t = db.get(NoteText, n.id)
            if t:
                db.delete(t)
            db.delete(n)
        db.flush()
        was, page = c.score or 0, (old.get("asked") or [""])[0]
        save(db, cid, {"sikayet": {**summary([{k: r[k] for k in ("at", "text", "stars", "url")} for r in good], f"https://www.sikayetvar.com/{page}"),
                                   "asked": old.get("asked") or []}})
        fixed += 1
        log(f"Лид {cid}: чужих жалоб {len(rows) - len(good)}, своих {len(good)}, сила {was:.0f} → {c.score:.0f}")
    log(f"Лидов с чужими жалобами исправлено: {fixed}")
    return fixed


def voice(company: Company) -> list[dict]:
    """Жалобы и отзывы клиентов для карточки: свежие и по теме сверху."""
    f = campaigns.data(company).get("facts") or {}
    rows = [{**x, "text": tidy(x["text"]), "ru": tidy(x.get("ru")), "src": src} for key, src in (("sikayet", "Şikayetvar"), ("reviews", "Google")) for x in (f.get(key) or {}).get("items") or []]
    return sorted(rows, key=lambda x: (x["stars"] <= 3, x["at"]), reverse=True)


def mood(pos: int, neg: int, total: int) -> str:
    if total < 5:
        return "мало данных"
    share = pos / total
    return "хорошее" if share >= .75 and neg / total <= .2 else "плохое" if share < .5 else "смешанное"


_MEMO: dict[str, tuple] = {}
IN_WORK = (Company.campaign.isnot(None), Company.status.in_(campaigns.TODO))


def _memo(db: Session, key: str, where, count):
    """Счёт по всем лидам держим в памяти, пока лиды не изменились и не сменился день."""
    now = campaigns.mark(db, *where)
    if _MEMO.get(key, (None,))[0] != now:
        _MEMO[key] = (now, count())
    return _MEMO[key][1]


def insights(db: Session, camp: dict) -> dict:
    mine = [Company.campaign == camp["id"], Company.is_demo.is_(False), Company.status != "disqualified"]
    return _memo(db, camp["id"], mine, lambda: _insights(db, mine))


def _insights(db: Session, mine: list) -> dict:
    """Что принёс API по одной кампании: отзывы, жалобы, реклама, активность ЛПР и вывод словами."""
    rows = list(db.scalars(select(Company).where(*mine).options(load_only(Company.id, Company.name, Company.domain, Company.audit))))
    f = {c.id: campaigns.facts(c) for c in rows}
    has = lambda key: [c for c in rows if f[c.id][key].get("src") == "apify"]
    rev, sik, ads, talk = (has(k) for k in ("reviews", "sikayet", "ads_meta", "talk"))
    rev, sik = ([c for c in cs if f[c.id][k].get("r") == SHAPE[k]] for k, cs in (("reviews", rev), ("sikayet", sik)))   # старые данные без оценок не считаем
    num = lambda cs, key, field: sum(f[c.id][key].get(field) or 0 for c in cs)
    n, pos, neg = num(rev, "reviews", "n"), num(rev, "reviews", "pos"), num(rev, "reviews", "neg")
    claims = num(sik, "sikayet", "n")
    about: dict[str, int] = {}
    for cs, key in ((rev, "reviews"), (sik, "sikayet")):
        for c in cs:
            for k, v in (f[c.id][key].get("about") or {}).items():
                about[k] = about.get(k, 0) + v
    tops = sorted(about.items(), key=lambda x: -x[1])[:5]
    live = [c for c in ads if f[c.id]["ads_meta"]["v"] is True]
    out = {"total": len(rows), "checked": len(rev), "places": sum(bool(f[c.id]["reviews"].get("place")) for c in rev),
           "reviewed": sum(bool(f[c.id]["reviews"].get("n")) for c in rev), "reviews": n, "pos": pos, "neg": neg, "mid": n - pos - neg,
           "avg": round(sum((f[c.id]["reviews"].get("avg") or 0) * (f[c.id]["reviews"].get("n") or 0) for c in rev) / n, 1) if n else None,
           "claims": claims, "asked": sum(not f[c.id]["sikayet"].get("none") for c in sik), "sik_checked": len(sik), "mood": mood(pos, neg + claims, n + claims), "topics": tops,
           "ads_checked": len(ads), "ads": len(live), "big": sum(campaigns.big_ads({**f[c.id], "ads_google": {"v": None}}) for c in live),
           "paid_manual": sum(f[c.id]["intake"]["v"] is True for c in live), "talk_checked": len(talk),
           "talk": [{"id": c.id, "name": c.name or c.domain, **f[c.id]["talk"]} for c in talk if f[c.id]["talk"]["v"]][:5]}
    hot = [c for c in rows if f[c.id]["reviews"].get("v") or f[c.id]["sikayet"].get("v")]
    out["hot"] = len(hot)
    said = [{"id": c.id, "name": c.name or c.domain, "hot": c in hot, **x} for c in rows for x in voice(c) if x["stars"] <= 3]
    said.sort(key=lambda x: (x["hot"], bool(set(x["topics"]) & set(TOPICS)), x["at"]), reverse=True)
    picked, names = [], set()
    for x in said:                                          # по одному примеру от компании
        if x["id"] not in names:
            names.add(x["id"])
            picked.append(x)
    out["examples"] = picked[:4]
    top_ads = sorted(live, key=lambda c: ((f[c.id]["ads_meta"].get("live") or 0), f[c.id]["ads_meta"].get("days") or 0), reverse=True)[:4]
    out["ad_examples"] = [{"id": c.id, "name": c.name or c.domain, "live": f[c.id]["ads_meta"].get("live"), "days": f[c.id]["ads_meta"].get("days"),
                           "manual": f[c.id]["intake"]["v"] is True} for c in top_ads]
    text = []
    if n + claims:
        text.append(f"Настроение клиентов {out['mood']}: хороших отзывов {pos} из {n}" + (f", жалоб на Şikayetvar {claims}." if claims else "."))
        if tops:
            text.append("Чаще всего недовольны: " + ", ".join(f"{k} ({v})" for k, v in tops[:3]) + ".")
        text.append(f"Повторяются жалобы на беспорядок у {len(hot)}: им можно писать про порядок в заявках." if hot
                    else "Повторяющихся жалоб на беспорядок за последние месяцы нет.")
    elif rev:
        text.append("Отзывов почти нет, по ним настроение не определить.")
    if ads:
        text.append(f"Реклама в Facebook или Instagram идёт у {len(live)} из {len(ads)}" + (f", у {out['paid_manual']} из них заявки принимают вручную." if out["paid_manual"] else "."))
    out["text"] = " ".join(text)
    return out
