"""Списки лидов «Новые» и «В работе»: считает и сортирует база, на страницу едут только лёгкие строки.

Короткий список (до INLINE лидов) отдаём целиком: он полностью открывается и без сети. Длинный — порциями по PAGE строк,
а содержимое карточки, её меню и заметки страница берёт отдельно (/leads/{cid}/card), когда карточку открыли.
"""
from types import SimpleNamespace
from urllib.parse import urlencode

from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.orm import Session, defer, selectinload

from . import campaigns
from .models import Company, LeadNote

PAGE, INLINE = 50, 40
HEAVY = (defer(Company.page_text), defer(Company.brief), defer(Company.compliance_note))     # в списках не нужны
QUEUES = {"first": "Пишем первым", "second": "Вторая очередь", "size": "Сначала уточнить размер", "weak": "Слабый сигнал"}
_sized = or_(Company.staff.isnot(None),Company.campaign.in_(("tr_finike","tr_kumluca","tr_demre","tr_kemer")))
_QUEUE = {"first": and_(_sized, Company.tier == "A"), "second": and_(_sized, Company.tier == "B"), "size": ~_sized,
          "weak": and_(_sized, or_(Company.tier.is_(None), Company.tier.notin_(["A", "B"])))}
NEW = (Company.is_demo.is_(False), Company.status.in_(campaigns.NOT_STARTED))
ALL = "*"                                                    # все кампании одним списком, так видят менеджеры
NEW_ORDER = {"name": [Company.name], "new": [Company.created_at.desc()]}


def in_campaign(cid: str):
    """Условие «лид этой кампании»; none — вне кампаний, в том числе с неизвестной кампанией."""
    if cid == ALL:
        return true()
    known = [c["id"] for c in campaigns.all_campaigns()]
    return or_(Company.campaign.is_(None), Company.campaign.notin_(known)) if cid == "none" else Company.campaign == cid


def note_flags(db: Session, ids: list[int], me: int, admin: bool) -> dict[int, SimpleNamespace]:
    """Точки на значках заметок: has — есть текст, own — его писал человек, rec — есть запись голоса."""
    seen = LeadNote.hidden_at.is_(None)
    if admin:                                                # суперадмин не видит только то, что удалил у себя сам
        seen = or_(seen, LeadNote.user_id.is_(None), LeadNote.user_id != me)
    flag = lambda cond: func.max(case((cond, 1), else_=0))
    text = func.coalesce(LeadNote.text, "") != ""
    rows = db.execute(select(LeadNote.company_id, flag(text), flag(and_(text, LeadNote.source.is_(None))), flag(LeadNote.audio_secs > 0))
                      .where(LeadNote.company_id.in_(ids), seen).group_by(LeadNote.company_id)) if ids else []
    return {cid: SimpleNamespace(has=bool(h), own=bool(o), rec=bool(r)) for cid, h, o, r in rows}


def light(db: Session, where: list, order: list, offset: int, me: int, admin: bool, limit: int = PAGE) -> list[dict]:
    """Строки списка: только то, что видно на свёрнутой карточке."""
    camp = Company.audit["camp"]
    q = (select(Company.id, Company.name, Company.domain, Company.tier, Company.score, Company.owner_id, Company.status, Company.campaign,
                Company.staff, camp["city"].as_string().label("city"), camp["reject"].as_string().label("reject"),
                camp["court_url"].as_string().label("court_url"))
         .where(*where).order_by(*order, Company.id).offset(offset).limit(limit))
    rows = db.execute(q).all()
    flags, none = note_flags(db, [r.id for r in rows], me, admin), SimpleNamespace(has=False, own=False, rec=False)
    return [{"c": r, "d": {"city": r.city, "size": r.staff, "reject": r.reject, "court_url": r.court_url}, "total": r.score or 0,
             "note": flags.get(r.id, none), "far": True} for r in rows]


def full(db: Session, where: list, order: list) -> list[dict]:
    """Карточки целиком, для коротких списков."""
    rows = db.scalars(select(Company).where(*where).options(*HEAVY, selectinload(Company.signals), selectinload(Company.notes))
                      .order_by(*order, Company.id).limit(INLINE)).all()
    return [campaigns.card(c) for c in rows]


def _part(db: Session, src: dict, where: list, order: list, n: int, short: bool, wait: bool, me: int, admin: bool) -> dict:
    """Одна очередь: строки сразу или адрес, откуда их взять при открытии."""
    if short:
        return {"n": n, "rows": full(db, where, order), "more": ""}
    if wait:
        return {"n": n, "rows": [], "more": url(src, 0)}
    return {"n": n, "rows": light(db, where, order, 0, me, admin), "more": url(src, PAGE) if n > PAGE else ""}


def url(src: dict, offset: int) -> str:
    return "/leads/rows?" + urlencode({**{k: v for k, v in src.items() if v}, "offset": offset}, doseq=True)


# ------------------------------------------------------------------ «Новые»

def new(admin: bool) -> list:
    """Что считать новым. У суперадмина назначенные лиды сразу переходят в «В работе», какой бы ни был статус."""
    return [*NEW, Company.owner_id.is_(None)] if admin else [*NEW]


def new_where(camp: str, queue: str, extra: list, admin: bool) -> list:
    return [*new(admin), in_campaign(camp), *([_QUEUE[queue]] if queue in _QUEUE else []), *extra]


def new_order(sort: str) -> list:
    return NEW_ORDER.get(sort, [Company.score.desc().nullslast()])


def fresh(db: Session, only: str, extra: list, f: dict, me: int, admin: bool) -> dict:
    """Вкладка «Новые»: суперадмину — очереди по кампаниям, менеджеру — один список."""
    where = [*new(admin), *extra, *([in_campaign(only)] if only else [])]
    count: dict[tuple, int] = {}
    if admin:
        queue = case(*((cond, key) for key, cond in _QUEUE.items()), else_="weak").label("queue")
        known = {c["id"] for c in campaigns.all_campaigns()}         # старые лиды вне кампаний видны в других разделах
        for camp, q, n in db.execute(select(Company.campaign, queue, func.count()).where(*where).group_by(Company.campaign, "queue")):
            if camp in known:
                key = (camp, q if f["sort"] not in NEW_ORDER else "all")
                count[key] = count.get(key, 0) + n
        camps = campaigns.all_campaigns()
    else:
        camps = [{"id": only or ALL}]
        if n := db.scalar(select(func.count(Company.id)).where(*where)):
            count[only or ALL, "all"] = n
    total, many = sum(count.values()), len({c for c, _ in count}) > 1
    short, found = total <= INLINE, any(f.get(k) for k in ("q", "owner", "wrote", "claims"))
    groups = []
    for camp in camps:
        queues = []
        for k in (k for k in (*QUEUES, "all") if count.get((camp["id"], k))):
            src = {"view": "new", "camp": camp["id"], "queue": k, **{x: f.get(x) for x in ("q", "owner", "wrote", "claims", "sort")}}
            wait = not found and (k != "all" or many)                     # закрытый блок загрузится, когда его откроют
            queues.append({"key": k, "title": QUEUES.get(k, ""), **_part(db, src, new_where(camp["id"], k, extra, admin), new_order(f["sort"]),
                                                                        count[camp["id"], k], short, wait, me, admin)})
        if queues:
            groups.append({"camp": camp, "n": sum(q["n"] for q in queues), "queues": queues})
    return {"groups": groups, "total": total, "found": found}


# ------------------------------------------------------------------ «В работе»

def work(db: Session, where: list, order: list, src: dict, found: bool, me: int, admin: bool) -> dict:
    if not admin:
        n = db.scalar(select(func.count(Company.id)).where(*where))
        groups = [{"id": ALL, "camp": None, **_part(db, {**src, "view": "work", "camp": ALL}, where, order, n, n <= INLINE, False, me, admin)}] if n else []
        return {"groups": groups, "total": n, "shown": sum(len(g["rows"]) for g in groups)}
    known = {c["id"] for c in campaigns.all_campaigns()}
    count: dict[str, int] = {}
    for camp, n in db.execute(select(Company.campaign, func.count()).where(*where).group_by(Company.campaign)):
        key = camp if camp in known else "none"
        count[key] = count.get(key, 0) + n
    total = sum(count.values())
    ids = [c["id"] for c in campaigns.all_campaigns() if c["id"] in count] + (["none"] if "none" in count else [])
    groups = [{"id": i, "camp": campaigns.get(i), **_part(db, {**src, "view": "work", "camp": i}, [*where, in_campaign(i)], order, count[i],
                                                          total <= INLINE, not found and len(ids) > 1, me, admin)} for i in ids]
    return {"groups": groups, "total": total, "shown": sum(len(g["rows"]) for g in groups)}


# ------------------------------------------------------------------ количества без названий, для /version

def counts(db: Session) -> dict:
    out = {c["id"]: dict(total=0, first=0, second=0, no_size=0, watch=0, rejected=0) for c in campaigns.all_campaigns()}
    for camp, status, tier, sized, n in db.execute(
            select(Company.campaign, Company.status, Company.tier, case((_sized, 1), else_=0).label("sized"), func.count())
            .where(Company.is_demo.is_(False), Company.campaign.in_(list(out)))
            .group_by(Company.campaign, Company.status, Company.tier, "sized")):
        o = out[camp]
        o["total"] += n
        if status == "disqualified":
            o["rejected"] += n
        elif status in campaigns.TODO:
            o["watch" if tier == "C" else "no_size" if not sized else "first" if tier == "A" else "second"] += n
    return out
