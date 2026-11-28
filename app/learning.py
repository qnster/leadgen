"""Самообучение приоритетов: какие ниши, сигналы и источники реально дают ответы.

Для каждого разреза считаем долю успешных лидов (позитивный ответ, встреча или сделка) среди тех,
кому мы написали, со сглаживанием к общему уровню: пока данных мало, коэффициент ≈ 1 и решают
стартовые веса из profile/niches.json; когда отправок становится много, решают реальные ответы.
Коэффициенты пересчитываются при ежедневном пересчёте качества и хранятся в таблице kv.
"""
from collections import defaultdict

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import KV, POSITIVE_REPLIES, ChatMessage, Company, Conversation, Event, Message, Reply
from .utils import utcnow

PRIOR_RATE = 0.03      # стартовое ожидание: ~3% позитивных ответов на холодный контакт
PRIOR_STRENGTH = 100   # сколько «виртуальных» отправок весит стартовое ожидание
MIN_CONTACTED = 15     # меньше контактов в разрезе — коэффициент не применяем (случайность)
MIN_MULT, MAX_MULT = 0.6, 1.6
DIMENSIONS = ("niche", "signal", "source", "channel")
KEY = "learned_multipliers"

_cache: dict = {}


def _outcomes(db: Session) -> tuple[dict[int, Company], set[int], set[int], dict[int, str]]:
    contacted, success, channel = set(), set(), {}
    # Письма в режиме DRY RUN помечены отправленными, но не ушли — ответов на них быть не может
    real = or_(Message.smtp_message_id.is_(None), Message.smtp_message_id.notlike("<dry-%"))
    for (cid,) in db.execute(select(Message.company_id).where(Message.status.in_(["sent", "bounced"]),
                                                             Message.is_demo.is_(False), real)).all():
        contacted.add(cid)
        channel[cid] = "email"
    rows = db.execute(select(Conversation.company_id, Conversation.channel).join(ChatMessage).where(
        ChatMessage.kind == "greeting", ChatMessage.status == "sent")).all()
    for cid, ch in rows:
        contacted.add(cid)
        channel.setdefault(cid, ch or "messenger")
    for cid, meta in db.execute(select(Event.company_id, Event.meta).where(Event.kind == "manual_sent")).all():
        if cid:
            contacted.add(cid)
            channel.setdefault(cid, (meta or {}).get("channel") or "manual")
    for (cid,) in db.execute(select(Reply.company_id).where(Reply.category.in_(list(POSITIVE_REPLIES)))).all():
        success.add(cid)
    for (cid,) in db.execute(select(Event.company_id).where(Event.kind.in_(["meeting", "won", "positive_reply"]))).all():
        if cid:
            success.add(cid)
    for cid, analysis in db.execute(select(Conversation.company_id, Conversation.analysis)).all():
        if (analysis or {}).get("intent") == "positive":
            success.add(cid)
    companies = {c.id: c for c in db.scalars(select(Company).where(Company.id.in_(contacted)))} if contacted else {}
    return companies, contacted, success, channel


def _key(c: Company, dim: str, channel: dict[int, str]) -> str:
    if dim == "niche":
        from . import niches
        return c.niche or niches.guess(c) or "unknown"
    if dim == "signal":
        return c.primary_signal or "none"
    if dim == "source":
        return c.source or "unknown"
    return channel.get(c.id, "unknown")


def compute(db: Session) -> dict:
    companies, contacted, success, channel = _outcomes(db)
    n_all = len(contacted)
    s_all = len(success & contacted)
    base = (s_all + PRIOR_RATE * PRIOR_STRENGTH) / (n_all + PRIOR_STRENGTH)
    out: dict = {"updated": utcnow().isoformat(timespec="seconds"), "contacted": n_all, "success": s_all,
                 "base_rate": round(base, 4)}
    for dim in DIMENSIONS:
        buckets: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for cid in contacted:
            c = companies.get(cid)
            if not c:
                continue
            b = buckets[_key(c, dim, channel)]
            b[0] += 1
            b[1] += 1 if cid in success else 0
        dim_out = {}
        for k, (n, s) in buckets.items():
            rate = (s + base * PRIOR_STRENGTH) / (n + PRIOR_STRENGTH)
            mult = max(MIN_MULT, min(MAX_MULT, rate / base)) if base and n >= MIN_CONTACTED else 1.0
            dim_out[k] = {"contacted": n, "success": s, "rate": round(s / n, 4) if n else 0,
                          "mult": round(mult, 3)}
        out[dim] = dim_out
    return out


def refresh(db: Session, log=print) -> dict:
    data = compute(db)
    row = db.get(KV, KEY)
    if row is None:
        db.add(KV(key=KEY, value=data))
    else:
        row.value = data
    db.commit()
    _cache.clear()
    _cache.update(data)
    log(f"Самообучение: контактов {data['contacted']}, успешных {data['success']}, "
        f"базовая конверсия {data['base_rate'] * 100:.1f}%")
    return data


def load(db: Session) -> dict:
    row = db.get(KV, KEY)
    _cache.clear()
    if row and row.value:
        _cache.update(row.value)
    return _cache


def mult(dim: str, key: str | None) -> float:
    return float(((_cache.get(dim) or {}).get(key or "") or {}).get("mult", 1.0))


def company_mult(company) -> tuple[float, dict]:
    """Итоговый выученный множитель лида и его состав (для объяснения на карточке)."""
    from . import niches
    parts = {"niche": mult("niche", company.niche or niches.guess(company)),
             "signal": mult("signal", company.primary_signal),
             "source": mult("source", company.source)}
    total = 1.0
    for v in parts.values():
        total *= v
    return max(0.5, min(1.8, total)), parts
