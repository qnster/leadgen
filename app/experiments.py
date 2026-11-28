"""A/B-тест углов первого письма с автоматическим выбором победителя (Thompson sampling).

Каждому первому письму назначается «угол» — способ зайти. Пока ответов мало, углы выпадают
примерно поровну; когда статистика копится, чаще выбирается угол с лучшей долей позитивных
ответов в этой группе ниш, но слабые углы иногда всё равно пробуются, чтобы не ошибиться рано.
"""
import random
from collections import defaultdict

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import POSITIVE_REPLIES, Message, Reply

ANGLES = {
    "observation": {
        "label": "Наблюдение + вопрос",
        "prompt": "Open with one concrete observation from the hooks, name its likely business consequence in a "
                  "few words, and end with a yes/no question offering a short list of fixes.",
    },
    "case_proof": {
        "label": "Наблюдение + похожий кейс",
        "prompt": "Open with one concrete observation from the hooks, then one sentence on what we did for a similar "
                  "client (use only the provided case study and only its stated result), and end with a yes/no "
                  "question about whether that would be useful for them.",
    },
    "free_review": {
        "label": "Бесплатный мини-аудит",
        "prompt": "Open with one concrete observation from the hooks, then offer a free one-page review: what we "
                  "would fix first, the rough effort and cost. End with 'want me to send it?'.",
    },
    "question_first": {
        "label": "Вопрос о процессе",
        "prompt": "Start with a short, specific question about how they currently handle something visible in the "
                  "facts (e.g. bookings, hiring developers, app updates), then one sentence on how we solved it for "
                  "others, and end with an interest-based question (not a meeting request).",
    },
}


def segment_of(company) -> str:
    from . import niches
    n = niches.get(company.niche or niches.guess(company))
    return n["group"] if n else "other"


def _counts(db: Session) -> dict[tuple[str, str], list[int]]:
    """(группа ниш, угол) -> [отправлено, позитивных]."""
    rows = db.execute(select(Message).where(Message.kind == "first", Message.variant.isnot(None),
                                            Message.status.in_(["sent", "bounced"]),
                                            or_(Message.smtp_message_id.is_(None),
                                                Message.smtp_message_id.notlike("<dry-%")))).scalars().all()
    positive = {cid for (cid,) in db.execute(select(Reply.company_id).where(
        Reply.category.in_(list(POSITIVE_REPLIES)))).all()}
    out: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for m in rows:
        key = (segment_of(m.company), m.variant)
        out[key][0] += 1
        out[key][1] += 1 if m.company_id in positive else 0
    return out


def choose(db: Session, company) -> str:
    seg = segment_of(company)
    counts = _counts(db)
    best, best_draw = None, -1.0
    for angle in ANGLES:
        n, s = counts.get((seg, angle), [0, 0])
        draw = random.betavariate(1 + s, 1 + max(0, n - s))
        if draw > best_draw:
            best, best_draw = angle, draw
    return best or "observation"


def report(db: Session) -> list[dict]:
    counts = _counts(db)
    rows = []
    for (seg, angle), (n, s) in sorted(counts.items()):
        rows.append({"segment": seg, "angle": angle, "label": ANGLES.get(angle, {}).get("label", angle),
                     "sent": n, "positive": s, "rate": round(100 * s / n, 1) if n else 0.0})
    return rows
