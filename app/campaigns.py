"""Кампании: поиск под конкретный рынок со своими требованиями и своей силой сигналов.

Сила (0–100) складывается из частей PARTS: запрос, найм, реклама, инвестиции, соцсети, контакт.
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
from urllib.parse import quote_plus

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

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
    if status == "awaiting" and c.status != "awaiting":
        db.add(Event(company_id=c.id, kind="awaiting"))
    if status in NOT_STARTED:                    # вернули в новые — отсчёт начнётся заново
        for e in db.scalars(select(Event).where(Event.company_id == c.id, Event.kind == "awaiting")):
            db.delete(e)
    c.status = status


TOP_HIRE = ("dev_hire", "process_hire")                 # разработчик или оптимизатор: самый сильный повод
VACANCY = (*TOP_HIRE, "manual_hire", "ops_hire", "any_hire")
NO_DECAY = ("ens_route", "manual_site")                 # правило и вид сайта не устаревают
RELIABILITY = {"origin": 1.0, "retold": 0.8, "headline": 0.5, "undated": 0.5}
# Сила (0–100): часть → (название, максимум). Главное — подтверждённый запрос и найм
PARTS = {"demand": ("Запрос", 40), "hiring": ("Найм", 20), "ads": ("Реклама", 12), "invest": ("Инвестиции", 12),
         "social": ("Соцсети", 8), "contact": ("Контакт", 8)}
CONTACT_POINTS = {"personal": 8, "named": 5, "generic": 2, "none": 0}
CONTACT_LABELS = {"personal": "личный LinkedIn или мессенджер", "named": "имя и должность на сайте",
                  "generic": "только общий телефон или почта", "none": "не нашли"}
CHECKS = {"ads_google": "Реклама в Google", "ads_meta": "Реклама в Facebook или Instagram",
          "social_active": "Посты в соцсетях за 30 дней"}      # это может отметить и человек


@lru_cache
def all_campaigns() -> list[dict]:
    return json.loads((BASE_DIR / "profile" / "campaigns.json").read_text(encoding="utf-8"))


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


def _reasons(company: Company, camp: dict) -> list[tuple[float, object]]:
    """Подтверждённые поводы, сильный — первым. Не прошедшие валидатор (verified) не считаются."""
    out = []
    for s in company.signals:
        d = s.detail or {}
        if s.type in camp["reasons"] and d.get("verified"):
            v = camp["reasons"][s.type] * RELIABILITY.get(d.get("source_kind"), 0.5) * _freshness(s)
            if v > 0:
                out.append((v, s))
    return sorted(out, key=lambda x: -x[0])


def facts(company: Company) -> dict:
    """Проверки лида: {ключ: {v, by, ...}}. Ответ человека важнее автоматического. v: true, false, "hint" или None."""
    d = data(company)
    auto, mine = d.get("facts") or {}, d.get("checks") or {}
    out = {k: dict(auto.get(k) or {"v": None}) for k in ("ads_meta", "ads_google", "social_active", "investment", "court", "sanctions")}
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
        bonus = 0
        d = s.detail or {}
        if s.type in VACANCY and (d.get("reposted") or (d.get("open") and _age(s) > 30)):
            bonus += 10
        if any(x.type != s.type for _, x in reasons[1:]):
            bonus += 10
        parts["demand"] = round(min(100, top + bonus) / 100 * PARTS["demand"][1], 1)
        lines.append((SIGNAL_LABELS.get(s.type, s.type), round(parts["demand"])))
    hired = max([int((s.detail or {}).get("count") or 0) for s in company.signals
                 if s.type == "hiring_any" and _freshness(s) > 0] or [0])
    if not hired and any(s.type in VACANCY for _, s in reasons):   # повод сам и есть вакансия
        hired = 1
    if any(s.type in TOP_HIRE for _, s in reasons):
        parts["hiring"] = 20
        lines.append(("Ищут разработчика или оптимизатора", 20))
    elif hired:
        parts["hiring"] = 20 if hired >= 6 else 15 if hired >= 3 else 10
        lines.append((f"Нанимают, вакансий: {hired}", parts["hiring"]))
    meta, google = f["ads_meta"]["v"], f["ads_google"]["v"]
    parts["ads"] = 12 if meta is True else 8 if google is True else 4 if meta == "hint" else 0
    if parts["ads"]:
        lines.append(("Реклама в Facebook или Instagram" if meta is True else "Реклама в Google" if google is True
                      else "На сайте есть рекламная метка Facebook", parts["ads"]))
    ages = [_age(s) for s in company.signals if s.type == "investment" and (s.detail or {}).get("verified")]
    if ages and min(ages) <= 365:
        parts["invest"] = 12 if min(ages) <= 183 else 6
        lines.append(("Инвестиции", parts["invest"]))
    if f["social_active"]["v"] is True:
        parts["social"] = PARTS["social"][1]
        lines.append(("Посты в соцсетях за 30 дней", parts["social"]))
    level = (data(company).get("checks") or {}).get("contact")
    parts["contact"] = CONTACT_POINTS.get(level, 0)
    if parts["contact"]:
        lines.append(("Контакт ЛПРа: " + CONTACT_LABELS[level], parts["contact"]))
    return {"parts": parts, "total": round(sum(parts.values()), 1), "lines": lines, "hired": hired,
            "top": reasons[0][1] if reasons else None, "others": [s for _, s in reasons[1:]]}


def apply(company: Company) -> None:
    camp, b = get(company.campaign), breakdown(company)
    company.score = b["total"]
    company.primary_signal = b["top"].type if b["top"] else None
    if b["total"] >= camp["first"] and b["top"]:
        company.tier = "A"
    else:
        company.tier = "B" if b["total"] >= camp["second"] else "C"


def _links(company: Company) -> dict:
    name = company.name or company.domain
    role = data(company).get("role") or "Genel Müdür"
    social = data(company).get("socials") or {}
    return {"linkedin": "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(f"{name} {role}"),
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


def card(company: Company) -> dict:
    rows = contacts(company)
    return {"c": company, "d": data(company), "b": breakdown(company), "links": _links(company), "search": search_url(company),
            "facts": facts(company), "contacts": rows, "texts": variants(company)}


REPEAT_DAYS = 7


def _repeat(db: Session, mine: list) -> list[dict]:
    """Написали один раз, 7 дней тишины — пора повторить. Второй раз уже не возвращаем."""
    rows = db.execute(select(Event.company_id, func.count(), func.max(Event.created_at)).where(
        Event.kind == "awaiting", Event.company_id.in_(select(Company.id).where(*mine, Company.status == "awaiting")))
        .group_by(Event.company_id)).all()
    due = {cid: at for cid, n, at in rows if n == 1 and at <= utcnow() - timedelta(days=REPEAT_DAYS)}
    if not due:
        return []
    leads = db.scalars(select(Company).where(Company.id.in_(due)).options(selectinload(Company.signals))
                       .order_by(Company.score.desc())).all()
    return [{**card(c), "sent_at": due[c.id]} for c in leads]


def followups(db: Session) -> dict[int, str]:
    """Лиды в работе, которым пора уделить внимание: {id: почему}."""
    from .models import ThreadMessage
    out = {x["c"].id: "Пора повторить" for x in _repeat(db, [])}
    last = {}
    replied = db.scalars(select(Company.id).where(Company.status == "replied")).all()
    for cid, way in db.execute(select(ThreadMessage.company_id, ThreadMessage.direction)
                               .where(ThreadMessage.company_id.in_(replied)).order_by(ThreadMessage.id)):
        last[cid] = way
    out.update({cid: "Ответил, ваш ход" for cid in replied if last.get(cid) == "in"})
    end = utcnow().replace(hour=23, minute=59, second=59)
    for cid, step in db.execute(select(Company.id, Company.next_step).where(
            Company.next_at <= end, Company.status.notin_([*NOT_STARTED, "won", "lost", "unsubscribed", "archived", "ignored", "disqualified"]))):
        out.setdefault(cid, step or "Следующий шаг")
    return out


def fresh(db: Session, only: str = "", *where, sort: str = "") -> tuple[list[dict], list[Company]]:
    """Вкладка «Новые»: все лиды со статусом «Новый». По кампаниям и отдельно вне кампаний."""
    order = {"name": [Company.name], "new": [Company.created_at.desc()]}.get(sort, [Company.score.desc().nullslast()])
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.status.in_(NOT_STARTED), *where)
                      .options(selectinload(Company.signals), selectinload(Company.notes)).order_by(*order, Company.id)).all()
    groups = []
    for camp in all_campaigns():
        cards = [card(c) for c in rows if c.campaign == camp["id"]] if only in ("", camp["id"]) else []
        if cards:
            sized = [x for x in cards if x["d"].get("size")]
            rest = [x for x in sized if x["c"].tier not in ("A", "B")]
            groups.append({"camp": camp, "n": len(cards), "queues": [("", cards)] if sort in ("name", "new") else [
                ("Пишем первым", [x for x in sized if x["c"].tier == "A"]),
                ("Вторая очередь", [x for x in sized if x["c"].tier == "B"]),
                ("Сначала уточнить размер", [x for x in cards if not x["d"].get("size")]),
                ("Слабый сигнал", rest)]})
    return groups, [c for c in rows if not get(c.campaign)] if only in ("", "none") else []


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


def about(db: Session) -> list[dict]:
    """Для окна «О кампании»: описание и ход поиска."""
    return [{"camp": k, "scan": scan_progress(db, k["id"])} for k in all_campaigns()]


def dashboard(db: Session, only: str = "") -> list[dict]:
    """По каждой кампании: счётчики и лиды на ручную обработку, самые сильные первыми."""
    out = []
    for camp in all_campaigns():
        if only and camp["id"] != only:
            continue
        mine = [Company.campaign == camp["id"], Company.is_demo.is_(False)]
        by_status = dict(db.execute(select(Company.status, func.count()).where(*mine).group_by(Company.status)).all())
        rows = db.scalars(select(Company).where(*mine, Company.status.in_(TODO), Company.tier.in_(["A", "B"]))
                          .options(selectinload(Company.signals))
                          .order_by(Company.score.desc(), Company.id).limit(100)).all()
        cards = [card(c) for c in rows]
        no_size = [x for x in cards if not x["d"].get("size")]     # сначала уточнить размер, потом писать
        cards = [x for x in cards if x["d"].get("size")]
        watch = db.scalar(select(func.count(Company.id)).where(*mine, Company.status.in_(TODO), Company.tier == "C"))
        repeat = _repeat(db, mine)
        due = {x["c"].id for x in repeat}
        waiting = db.scalars(select(Company).where(*mine, Company.status == "awaiting").options(selectinload(Company.signals))
                             .order_by(Company.updated_at.desc()).limit(100)).all()
        answered = db.scalars(select(Company).where(*mine, Company.status.in_(["replied", "meeting", "proposal"]))
                              .options(selectinload(Company.signals)).order_by(Company.updated_at.desc()).limit(100)).all()
        out.append({"camp": camp, "answered": [card(c) for c in answered], "sent": [card(c) for c in waiting if c.id not in due], "no_size": no_size, "scan": scan_progress(db, camp["id"]), "first": [x for x in cards if x["c"].tier == "A"],
                    "second": [x for x in cards if x["c"].tier == "B"], "total": sum(by_status.values()),
                    "repeat": repeat,
                    "watch": watch, "awaiting": by_status.get("awaiting", 0) + by_status.get("contacted", 0),
                    "replied": by_status.get("replied", 0), "rejected": by_status.get("disqualified", 0)})
    return out
