"""Кампании: поиск под конкретный рынок со своими требованиями и своей силой сигналов.

Сила (0–100) складывается из частей PARTS: главный сигнал, второй сигнал, реклама, контакт, инвестиции, соцсети.
Обычный найм, новая кнопка или правка на сайте — шум, баллов не дают.
Описание кампании, веса поводов и пороги — в profile/campaigns.json.

Данные лида кампании лежат в audit["camp"]: city, size, role, role_ru, question, question_ru, russia_office,
about = {does, markets, head, area}, contacts = [{kind, value, name, role, level: lpr/company, source}],
sent = {id контакта: дата}, texts = [{kind, tr, ru, next_tr, next_ru}] (см. texts.py),
facts — автоматические проверки (checks.py), checks — ответы человека: {ads_google, ads_meta, social_active: true/false;
contact: personal/named/generic/none}. Неизвестное баллов не даёт.
"""
import hashlib
import json
from datetime import timedelta
from functools import lru_cache
from types import SimpleNamespace
from urllib.parse import quote_plus

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer, selectinload

from .channels import CHANNELS
from .config import BASE_DIR
from .models import SIGNAL_LABELS, Company, Event
from .utils import utcnow

TODO = ("linkedin_task", "manual_review")               # ждут ручной обработки
NOT_STARTED = ("new", "enriched", "queued", "linkedin_task", "manual_review", "needs_domain", "unreachable")  # ещё не писали
# Статусы, которые видит человек: ключ → (название, какие статусы базы сюда входят)
STAGES = {
    "linkedin_task": ("Новый", NOT_STARTED),
    "awaiting": ("Отправлено", ("awaiting", "contacted")),
    "replied": ("Ведётся коммуникация", ("replied", "proposal", "won")),
    "meeting": ("Ожидается встреча", ("meeting",)),
    "lost": ("Получен отказ", ("lost", "unsubscribed")),
    "ignored": ("Игнор или ошибка", ("ignored",)),
    "archived": ("Архив", ("archived", "disqualified", "nurture")),
}
STAGE_ICONS = {"linkedin_task": "✨", "awaiting": "📨", "replied": "💬", "meeting": "📅", "lost": "❌", "ignored": "🔕",
               "archived": "🗄️"}
ARCHIVE = STAGES["archived"][1]
_STAGE = {s: key for key, (_, group) in STAGES.items() for s in group}


def stage_of(status: str) -> str:
    return _STAGE.get(status, "linkedin_task")


def set_status(db: Session, c: Company, status: str) -> None:
    """Меняет статус и ведёт отсчёт до напоминания: 7 дней тишины после первого сообщения."""
    from .sync import outdated
    if outdated(db, c.id):
        return
    if status == "awaiting" and c.status != "awaiting":
        db.add(Event(company_id=c.id, kind="awaiting"))
    if status in NOT_STARTED:                    # вернули в новые — отсчёт начнётся заново
        for e in db.scalars(select(Event).where(Event.company_id == c.id, Event.kind == "awaiting")):
            db.delete(e)
    c.status = status


TOP_HIRE = ("dev_hire", "system_hire", "process_hire")  # разработчик, CRM/ERP/IT или оптимизатор: на порядок уже есть бюджет
VACANCY = (*TOP_HIRE, "manual_hire", "ops_hire", "any_hire")
NO_DECAY = ("ens_route", "manual_site")                 # правило и вид сайта не устаревают
SINGLE_MANUAL = 60                                      # одна свежая вакансия на ручную работу; две или старше 30 дней — полный вес
# Второй сигнал усиливает первый, только если он из другой группы
GROUP = {**dict.fromkeys(("dev_hire", "system_hire", "process_hire"), "system"), "manual_hire": "manual", "ops_hire": "manual",
         "manual_site": "manual", "new_ops_head": "people", "job_change": "people", "dept_growth": "growth", "geo_expansion": "growth",
         "new_site": "growth", "fleet_growth": "growth", "acquisition": "growth", "competitor_engaged": "talk", "topic_engaged": "talk"}
RELIABILITY = {"origin": 1.0, "retold": 0.8, "headline": 0.5, "undated": 0.5}
# Сила (0–100): часть → (название, максимум). Главное — точный подтверждённый сигнал
PARTS = {"demand": ("Сигнал", 50), "second": ("Второй сигнал", 15), "ads": ("Реклама", 15), "contact": ("Контакт", 10),
         "invest": ("Инвестиции", 5), "social": ("Соцсети", 5)}
CONTACT_POINTS = {"personal": 10, "named": 6, "generic": 2, "none": 0}
CONTACT_LABELS = {"personal": "личный LinkedIn или мессенджер", "named": "имя и должность на сайте",
                  "generic": "только общий телефон или почта", "none": "не нашли"}
CHECKS = {"ads_google": "Реклама в Google", "ads_meta": "Реклама в Facebook или Instagram",
          "social_active": "Посты в соцсетях за 30 дней"}      # это может отметить и человек


@lru_cache
def all_campaigns() -> list[dict]:
    rows = json.loads((BASE_DIR / "profile" / "campaigns.json").read_text(encoding="utf-8"))
    for key, city in (("tr_finike", "Finike"), ("tr_kumluca", "Kumluca"), ("tr_demre", "Demre"), ("tr_kemer", "Kemer")):
        rows.append(dict(id=key, icon="📍", name=f"{city} · все отрасли", country="TR",
            about=f"Частный бизнес в районе {city}, Анталья",
            requirements=["Любой размер. Штат от 20 и признаки оборота дают бонус", "Местное предприятие или подтверждённое подразделение"],
            excluded=["Стоп-лист, архив, дубли и госучреждения"],
            sources=["Публичные профили компаний", "OpenStreetMap", "Сайты предприятий"],
            notes=["Размер компании может отличаться от штата филиала. Оценки по выручке требуют проверки.",
                   "Запуск через журнал поиска. Без рассылки. Наличие компании не означает спрос."],
            reasons={k:v for k,v in rows[0]["reasons"].items() if k != "ens_route"},
            first=rows[0]["first"], second=rows[0]["second"],
            search=dict(ask=f"Все отрасли в {city}. Штат или признаки оборота. Вакансии и новости влияют только на приоритет.",
                        who=["Все отрасли"], where=[city], words=["ERP", "Excel", "ввод данных", "разработка"],
                        fresh="для датированных вакансий и новостей до 90 дней")))
    return rows


def get(cid: str | None) -> dict | None:
    return next((c for c in all_campaigns() if c["id"] == cid), None)


def data(company: Company) -> dict:
    return (company.audit or {}).get("camp") or {}


def _age(s) -> int:
    return max(0, (utcnow() - (s.detected_at or s.created_at or utcnow())).days)


def _freshness(s) -> float:
    if s.type in NO_DECAY or (s.type in VACANCY and (s.detail or {}).get("open")):
        return 1.0
    age = _age(s)
    return 1.0 if age <= 30 else 0.7 if age <= 60 else 0.4 if age <= 90 else 0.0


def overloaded(company: Company) -> bool:
    """Ручной труд не справляется: ищут двух и больше таких людей или вакансия висит дольше 30 дней."""
    live = [s for s in company.signals if s.type == "manual_hire" and (s.detail or {}).get("verified") and _freshness(s) > 0]
    old = any((s.detail or {}).get("reposted") or ((s.detail or {}).get("open") and not (s.detail or {}).get("undated") and _age(s) > 30)
              for s in live)
    quotes, urls = {(s.detail or {}).get("quote") or s.evidence_url for s in live}, {s.evidence_url for s in live}
    return old or (len(quotes) > 1 and len(urls) > 1)          # две разные вакансии, а не одна с двух сайтов


def big_ads(f: dict) -> bool:
    """Реклама с бюджетом: 10 и больше живых объявлений или крутится дольше 30 дней."""
    return any(g["v"] is True and ((g.get("live") or 0) >= 10 or (g.get("days") or 0) >= 30) for g in (f["ads_google"], f["ads_meta"]))


def _paid_manual(company: Company, f: dict, weight: float) -> tuple[float, object] | None:
    """Платят за рекламу, а на сайте только форма или WhatsApp. По отдельности это шум, вместе — точный сигнал."""
    if f["intake"]["v"] is not True or not (f["ads_google"]["v"] is True or f["ads_meta"]["v"] is True):
        return None
    how = {"form": "простая форма", "whatsapp": "WhatsApp", "both": "простая форма и WhatsApp"}.get(f["intake"].get("how"), "простая форма")
    s = SimpleNamespace(type="paid_manual", evidence_url=f"https://{company.domain}", detected_at=None,
                        detail={"verified": True, "source_kind": "origin", "quote_ru": f"Реклама идёт сейчас, на сайте для заявок: {how}",
                                "undated": False})
    return (weight if big_ads(f) else weight - 20, s)


def _reasons(company: Company, camp: dict) -> list[tuple[float, object]]:
    """Подтверждённые поводы, сильный — первым. Не прошедшие валидатор (verified) не считаются."""
    combo = _paid_manual(company, facts(company), camp["reasons"].get("paid_manual", 0))
    out, busy = [combo] if combo else [], overloaded(company)
    for s in company.signals:
        d = s.detail or {}
        if s.type in camp["reasons"] and d.get("verified"):
            w = camp["reasons"][s.type]
            if s.type == "manual_hire" and not busy:
                w = SINGLE_MANUAL
            if d.get("by") == "linkedin":                   # комментарий сильнее лайка, несколько реакций сильнее одной
                w *= (1.4 if d.get("comments") else 1) * (1.2 if (d.get("comments") or 0) + (d.get("likes") or 0) >= 3 else 1)
            v = w * RELIABILITY.get(d.get("source_kind"), 0.5) * _freshness(s)
            if v > 0:
                out.append((v, s))
    return sorted(out, key=lambda x: -x[0])


def facts(company: Company) -> dict:
    """Проверки лида: {ключ: {v, by, ...}}. Ответ человека важнее автоматического. v: true, false, "hint" или None."""
    d = data(company)
    auto, mine = d.get("facts") or {}, d.get("checks") or {}
    out = {k: dict(auto.get(k) or {"v": None}) for k in ("ads_meta", "ads_google", "social_active", "investment", "court", "sanctions", "intake", "reviews", "sikayet", "talk")}
    for k in CHECKS:
        if isinstance(mine.get(k), bool):
            out[k] = {"v": mine[k], "by": "me"}
    return out


def breakdown(company: Company) -> dict:
    """Из чего сложилась сила: баллы по частям (PARTS) и строки-объяснения."""
    camp, f = get(company.campaign), facts(company)
    reasons = _reasons(company, camp)
    parts, lines = dict.fromkeys(PARTS, 0), []
    if reasons:
        top, s = reasons[0]
        parts["demand"] = round(min(100, top) / 100 * PARTS["demand"][1], 1)
        lines.append((SIGNAL_LABELS.get(s.type, s.type), round(parts["demand"])))
        other = next(((v, x) for v, x in reasons[1:] if GROUP.get(x.type, x.type) != GROUP.get(s.type, s.type)), None)
        if other:
            parts["second"] = round(min(PARTS["second"][1], other[0] * .2), 1)
            lines.append((SIGNAL_LABELS.get(other[1].type, other[1].type), round(parts["second"])))
    talk = next(((v, x) for v, x in reasons[1:] if GROUP.get(x.type) == "talk"), None)
    if talk and other and talk[1] is not other[1]:              # интерес ЛПР к теме усиливает любой другой сигнал
        extra = round(min(PARTS["second"][1] - parts["second"], talk[0] * .2), 1)
        if extra > 0:
            parts["second"] = round(parts["second"] + extra, 1)
            lines.append((SIGNAL_LABELS[talk[1].type], round(extra)))
    hired = max([int((s.detail or {}).get("count") or 0) for s in company.signals
                 if s.type == "hiring_any" and _freshness(s) > 0] or [0])
    if not hired and any(s.type in VACANCY for _, s in reasons):   # повод сам и есть вакансия
        hired = 1
    meta, google = f["ads_meta"]["v"], f["ads_google"]["v"]
    parts["ads"] = 15 if big_ads(f) else 10 if meta is True or google is True else 3 if meta == "hint" else 0
    if parts["ads"]:
        lines.append(("Реклама в Facebook или Instagram" if meta is True else "Реклама в Google" if google is True
                      else "На сайте есть рекламная метка Facebook", parts["ads"]))
    ages = [_age(s) for s in company.signals if s.type == "investment" and (s.detail or {}).get("verified")]
    if ages and min(ages) <= 365:
        parts["invest"] = 5 if min(ages) <= 183 else 3
        lines.append(("Инвестиции", parts["invest"]))
    if f["social_active"]["v"] is True:
        parts["social"] = PARTS["social"][1]
        lines.append(("Посты в соцсетях за 30 дней", parts["social"]))
    level = (data(company).get("checks") or {}).get("contact")
    parts["contact"] = CONTACT_POINTS.get(level, 0)
    if parts["contact"]:
        lines.append(("Контакт ЛПРа: " + CONTACT_LABELS[level], parts["contact"]))
    if company.campaign in ("tr_finike","tr_kumluca","tr_demre","tr_kemer"):
        district = data(company)
        bonus = {1: 8, 2: 14, 3: 20}.get(district.get("scale_level"), 0)
        if (district.get("size_mid") or 0) >= 20:
            bonus = 20
        elif (district.get("size_estimate") or 0) >= 20:
            bonus = max(14, bonus)
        turnover = district.get("turnover_staff_equivalent")
        if (type(turnover) in (int, float) and turnover >= 20 and district.get("turnover_source")
                and district.get("turnover_method")):
            bonus = max(14, bonus)
        if bonus:
            before = parts["demand"]
            parts["demand"] = min(50,before+bonus)
            lines.append(("Масштаб бизнеса",parts["demand"]-before))
    reviews = f.get("reviews") or {}
    count = reviews.get("review_count")
    if reviews.get("place") and type(count) is int and count >= 50:
        points = next(w for limit,w in ((1000,12),(500,9),(200,6),(50,3)) if count >= limit)
        gain = min(points, 50 - parts["demand"])
        if gain > 0:
            parts["demand"] += gain
            lines.append((f"Google Maps · {count} отзывов", gain))
    return {"parts": parts, "total": round(sum(parts.values()), 1), "lines": lines, "hired": hired, "busy": overloaded(company),
            "top": reasons[0][1] if reasons else None, "others": [s for _, s in reasons[1:]]}


def rate(company: Company) -> dict:
    """Сила, главный сигнал и очередь лида по его данным на сегодня."""
    camp, b = get(company.campaign), breakdown(company)
    tier = "A" if b["total"] >= camp["first"] and b["top"] else "B" if b["total"] >= camp["second"] else "C"
    return {"score": b["total"], "primary_signal": b["top"].type if b["top"] else None, "tier": tier}


def apply(company: Company) -> None:
    for key, value in rate(company).items():
        setattr(company, key, value)


RULES = 4                                                # подняли — сервер при запуске пересчитает всех лидов


def score_state(db: Session) -> str:
    """rules — правила силы изменились, day — сегодня ещё не пересчитывали, пусто — всё свежее."""
    from .models import KV
    v = getattr(db.get(KV, "score_rules"), "value", None) or {}
    return "rules" if v.get("v") != RULES else "day" if v.get("day") != f"{utcnow():%Y-%m-%d}" else ""


def rescore(db: Session) -> int:
    """Пересчитать лидов кампаний: списки сортирует база по сохранённой силе, а сигналы со временем слабеют. Раз в день."""
    from .models import KV
    if not score_state(db):
        return 0
    t, n = Company.__table__, 0
    ids = list(db.scalars(select(Company.id).where(Company.campaign.isnot(None))))
    for i in range(0, len(ids), 200):
        rows = db.scalars(select(Company).where(Company.id.in_(ids[i:i + 200]))
                          .options(defer(Company.page_text), defer(Company.brief), selectinload(Company.signals))).all()
        for c in rows:
            new = rate(c) if get(c.campaign) else {}
            if any(getattr(c, k) != v for k, v in new.items()):       # updated_at не трогаем: лид никто не менял
                db.execute(t.update().where(t.c.id == c.id).values(**new, updated_at=t.c.updated_at))
                n += 1
        db.commit()
        db.expunge_all()
    db.merge(KV(key="score_rules", value={"v": RULES, "day": f"{utcnow():%Y-%m-%d}"}))
    db.commit()
    return n


def _links(company: Company) -> dict:
    name = company.name or company.domain
    role = data(company).get("role") or "Genel Müdür"
    social = data(company).get("socials") or {}
    return {"linkedin": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(f"{name} {role}"),
            "reviews": "https://www.google.com/maps/search/?api=1&query=" + quote_plus(f"{name} {data(company).get('city') or ''}".strip()),
            "people": (social.get("linkedin", "").rstrip("/") + "/people/") if social.get("linkedin") else "",
            "jobs": (social.get("linkedin", "").rstrip("/") + "/jobs/") if social.get("linkedin") else
                    "https://www.linkedin.com/jobs/search/?keywords=" + quote_plus(name),
            "posts": "https://www.linkedin.com/search/results/content/?keywords=" + quote_plus(name),
            "ads_google": f"https://adstransparency.google.com/?region=TR&domain={quote_plus(company.domain)}",
            "ads_meta": "https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=TR"
                        f"&search_type=keyword_unordered&q={quote_plus(name)}",
            "social_active": social.get("linkedin") or social.get("instagram") or social.get("facebook")
                             or "https://www.google.com/search?q="
                             + quote_plus(f"{name} (site:linkedin.com/company OR site:instagram.com)"),
            "size": "https://www.google.com/search?q=" + quote_plus(f"{name} çalışan sayısı"),
            "court": data(company).get("court_url") or "https://www.ilan.gov.tr/ilan/tum-ilanlar",
            "sanctions": "https://www.sanctionsmap.eu/"}


CONTACT_KINDS = {**CHANNELS, "phone": {"label": "Телефон", "short": "☎", "color": "#0F766E"}}
_KIND_ORDER = ["linkedin", "whatsapp", "telegram", "email", "phone", "x", "instagram", "facebook"]


def contact_url(kind: str, value: str) -> str:
    digits = "".join(ch for ch in value if ch.isdigit())
    if kind == "email":
        return f"mailto:{value}"
    if kind == "phone":
        return f"tel:{'+' if value.startswith('+') else ''}{digits}"
    if kind == "whatsapp":
        return f"https://wa.me/{digits}"
    if kind == "telegram":
        return f"https://t.me/{value.lstrip('@')}"
    return value if value.startswith(("https://", "http://")) else f"https://{value}"


def contacts(company: Company) -> list[dict]:
    """Контакты для карточки: сначала ЛПР и руководство, потом контакты компании, по одному на канал.
    Поиск человека в LinkedIn появляется, только когда других контактов нет совсем."""
    d = data(company)
    rows = [dict(x) for x in d.get("contacts") or [] if x.get("kind") in CONTACT_KINDS and x.get("value")]
    known = {x["kind"] for x in rows if x.get("level") != "lpr"}
    rows += [{"kind": k, "value": v, "level": "company"} for k, v in (d.get("socials") or {}).items()
             if k in CONTACT_KINDS and v and k not in known]
    rows.sort(key=lambda x: (x.get("level") != "lpr", _KIND_ORDER.index(x["kind"]) if x["kind"] in _KIND_ORDER else 9,
                             bool(x.get("stale")), not x.get("role")))   # номер отдела сотрудничества важнее общего
    head, seen, one = d.get("head") or {}, set(), []
    for x in rows:                                # личный контакт заменяет общий того же канала
        if x.get("level") == "lpr" or x["kind"] not in seen:
            one.append(x)
        seen.add(x["kind"])
    rows = one
    if not rows:
        rows.insert(0, {"kind": "linkedin", "level": "lpr", "search": True, "value": "search", "name": head.get("name"),
                        "role": head.get("role") or d.get("role_ru") or "генеральный директор",
                        "url": search_url(company)})
    sent = d.get("sent") or {}
    for x in rows:
        x["id"] = hashlib.md5(f"{x['kind']}:{x['value']}".encode()).hexdigest()[:10]
        x["url"] = x.get("url") or contact_url(x["kind"], x["value"])
        x["sent"] = sent.get(x["id"])
    return rows


def variants(company: Company) -> list[dict]:
    """До трёх коротких текстов на выбор. Новому лиду — первые вопросы, лиду в работе — продолжения."""
    texts = (data(company).get("texts") or [])[:3]
    out = [{"tr": t["tr"], "ru": t.get("ru")} for t in texts]
    if company.status not in NOT_STARTED:
        out = [{"tr": t["next_tr"], "ru": t.get("next_ru")} for t in texts if t.get("next_tr")] + out
    return list({t["tr"]: t for t in out}.values())[:3]


def search_url(company: Company) -> str:
    d = data(company)
    who = (d.get("head") or {}).get("name") or d.get("role") or "Genel Müdür"
    return "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(f"{who} {company.name or company.domain}")


def hires(company: Company) -> list[dict]:
    """Кого нанимают: слова из вакансии и ссылка. Открытые и свежие сверху, одна ссылка — одна строка."""
    out, seen = [], set()
    rows = [s for s in company.signals if s.type in VACANCY or s.type == "hiring_any"]
    for s in sorted(rows, key=lambda s: (s.type == "hiring_any", (s.detail or {}).get("open") is False, _age(s))):
        d, url = s.detail or {}, s.evidence_url if (s.evidence_url or "").startswith(("https://", "http://")) else ""
        who = "" if s.type == "hiring_any" else (d.get("quote_ru") or d.get("quote") or SIGNAL_LABELS.get(s.type, s.type))
        if (url or who) in seen or not (url or who):
            continue
        seen.add(url or who)
        out.append({"who": who, "url": url, "count": int(d.get("count") or 0), "closed": d.get("open") is False,
                    "at": "" if d.get("undated") or not s.detected_at else s.detected_at.isoformat()})
    return out


def card(company: Company) -> dict:
    rows = contacts(company)
    b = breakdown(company)
    return {"c": company, "d": data(company), "b": b, "total": b["total"], "links": _links(company), "search": search_url(company),
            "facts": facts(company), "contacts": rows, "texts": variants(company), "hires": hires(company)}


REPEAT_DAYS = 7


def repeat_due(db: Session, *mine) -> dict[int, object]:
    """Написали один раз, 7 дней тишины — пора повторить: {id: когда писали}. Второй раз уже не напоминаем."""
    rows = db.execute(select(Event.company_id, func.max(Event.created_at)).join(Company, Company.id == Event.company_id)
                      .where(Event.kind == "awaiting", Company.status == "awaiting", *mine).group_by(Event.company_id)
                      .having(func.count() == 1, func.max(Event.created_at) <= utcnow() - timedelta(days=REPEAT_DAYS)))
    return dict(rows.all())


def followups(db: Session) -> dict[int, str]:
    """Лиды в работе, которым пора уделить внимание: {id: почему}."""
    from .models import ThreadMessage
    out = dict.fromkeys(repeat_due(db), "Пора повторить")
    last = (select(func.max(ThreadMessage.id)).join(Company, Company.id == ThreadMessage.company_id)
            .where(Company.status == "replied").group_by(ThreadMessage.company_id))
    out.update(dict.fromkeys(db.scalars(select(ThreadMessage.company_id).where(ThreadMessage.id.in_(last), ThreadMessage.direction == "in")),
                             "Ответил, ваш ход"))
    end = utcnow().replace(hour=23, minute=59, second=59)
    for cid, step in db.execute(select(Company.id, Company.next_step).where(
            Company.next_at <= end, Company.status.notin_([*NOT_STARTED, "won", "lost", "unsubscribed", "archived", "ignored", "disqualified"]))):
        out.setdefault(cid, step or "Следующий шаг")
    return out


def mark(db: Session, *where) -> list:
    """Отпечаток набора лидов: пока он тот же, пересчитывать нечего. День нужен там, где данные устаревают по дате."""
    n, at = db.execute(select(func.count(), func.max(Company.updated_at)).where(*where)).one()
    return [n, at.isoformat() if at else "", f"{utcnow():%Y-%m-%d}"]


def switcher(db: Session, *where) -> list[dict]:
    """Кампании для переключателя: {id, name, n}. «none» — лиды вне кампаний, если они есть."""
    n = dict(db.execute(select(Company.campaign, func.count()).where(Company.is_demo.is_(False), *where)
                        .group_by(Company.campaign)).all())
    out = [{"id": c["id"], "name": c["name"], "n": n.get(c["id"], 0)} for c in all_campaigns()]
    rest = sum(v for k, v in n.items() if not get(k))
    return out + ([{"id": "none", "name": "Без кампании", "n": rest}] if rest else [])


def scan_progress(db: Session, cid: str) -> dict | None:
    from .models import KV
    row = db.get(KV, f"{cid}_scan")
    if not row or not row.value:
        return None
    v = row.value
    return {"checked": len(v.get("done") or {}), "total": v.get("total") or 0, "finished": bool(v.get("finished")), "stop": v.get("stop")}


SIGNAL_ICONS = {"rfp": "📋", "ops_complaints": "💢", "dev_hire": "👩‍💻", "system_hire": "🧩", "process_hire": "🛠️", "paid_manual": "📣",
                "manual_hire": "⌨️", "new_ops_head": "👔", "acquisition": "🤝", "geo_expansion": "🗺️", "job_change": "🔁", "dept_growth": "📈",
                "ens_route": "🚛", "new_site": "🏢", "competitor_engaged": "👀", "fleet_growth": "🚚", "topic_engaged": "💬", "ops_hire": "📄",
                "manual_site": "🖐️"}
ONLY_HUMAN = ("ops_complaints", "job_change", "dept_growth", "competitor_engaged", "topic_engaged")   # поиск их не собирает


def overview(db: Session, camp: dict) -> dict:
    """Страница кампании: сколько лидов на каждом шаге и какой сигнал у скольких главный."""
    rows = db.execute(select(Company.status, Company.tier, Company.primary_signal, Company.staff)
                      .where(Company.campaign == camp["id"], Company.is_demo.is_(False))).all()
    new = [r for r in rows if r[0] in NOT_STARTED]
    sized = new if camp["id"] in ("tr_finike","tr_kumluca","tr_demre","tr_kemer") else [r for r in new if r[3]]
    main: dict[str, int] = {}
    for r in rows:
        if r[2] and r[0] != "disqualified":
            main[r[2]] = main.get(r[2], 0) + 1
    signals = [{"type": t, "w": w, "points": round(w / 100 * PARTS["demand"][1]), "icon": SIGNAL_ICONS.get(t, "•"), "n": main.get(t, 0),
                "by": "программа (Apify)" if t in ("ops_complaints", "competitor_engaged", "topic_engaged") else "пока не собираем" if t in ONLY_HUMAN else "считает программа" if t == "paid_manual"
                      else "находит поиск"}
               for t, w in sorted(camp["reasons"].items(), key=lambda x: -x[1])]
    return {"total": len(rows), "rejected": sum(r[0] == "disqualified" for r in rows), "started": len(rows) - len(new) - sum(r[0] == "disqualified" for r in rows),
            "first": sum(r[1] == "A" for r in sized), "second": sum(r[1] == "B" for r in sized),
            "weak": sum(r[1] not in ("A", "B") for r in sized), "no_size": len(new) - len(sized),
            "signals": signals, "scan": scan_progress(db, camp["id"])}
