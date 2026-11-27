"""Скоринг: соответствие ICP × сила сигналов × свежесть. Потом заменить моделью на исходах."""
import math

from .models import Company
from .utils import utcnow


def apply(company: Company) -> None:
    signals = company.signals
    by_type: dict[str, float] = {}
    for s in signals:
        by_type[s.type] = max(by_type.get(s.type, 0), s.strength or 0)
    intent = min(1.0, sum(by_type.values()))
    if signals:
        newest = max((s.detected_at or s.created_at) for s in signals)
        age = max(0, (utcnow() - newest).days)
    else:
        age = 365
    fresh = max(0.25, math.exp(-age / 90))
    fit = company.fit if company.fit is not None else 50
    company.score = round(fit * (0.4 + 0.6 * intent) * fresh, 1)
    company.primary_signal = max(by_type, key=by_type.get) if by_type else None
    if company.score >= 60 and len(by_type) >= 2:
        company.tier = "A"
    elif company.score >= 35:
        company.tier = "B"
    else:
        company.tier = "C"
