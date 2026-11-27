"""Скоринг лида = соответствие ICP × сила сигналов (с затуханием) × достижимость.

- Каждый тип сигнала затухает со своим «периодом полураспада»: запрос на подрядчика устаревает за дни,
  вакансия — за месяц, раунд — за 2–3 месяца, видимые проблемы (плохие отзывы, медленный сайт) не устаревают.
- Несколько независимых сигналов складываются как вероятности (1 - Π(1 - w)) и дают бонус,
  если они из разных «семейств» (явная потребность / деньги / видимая боль).
- Достижимость: личный email лучше общего, форма и мессенджер — хуже, только LinkedIn — ещё хуже.
Веса — стартовые; после ~100–150 отправок на сигнал их стоит пересчитать по реальным ответам.
"""
from .models import Company
from .utils import utcnow

HALF_LIFE_DAYS = {"freelancer_request": 10, "hiring_devs": 30, "funding_round": 75, "yc_startup": 120}
FAMILY = {
    "freelancer_request": "need", "hiring_devs": "need",
    "funding_round": "money", "yc_startup": "money",
}  # остальные сигналы — «видимая боль»


def signal_weight(s) -> float:
    w = s.strength or 0
    hl = HALF_LIFE_DAYS.get(s.type)
    if hl:
        age = max(0, (utcnow() - (s.detected_at or s.created_at)).days)
        w *= 0.5 ** (age / hl)
    return w


def reachability(company: Company) -> float:
    contacts = [c for c in company.contacts if c.mx_ok is not False]
    if any(not c.is_generic for c in contacts):
        return 1.0
    if contacts:
        return 0.9
    if any(s.kind in ("telegram", "whatsapp") for s in getattr(company, "socials", [])):
        return 0.85
    if (company.audit or {}).get("contact_form") or any(s.kind in ("instagram", "facebook")
                                                         for s in getattr(company, "socials", [])):
        return 0.75
    return 0.6


def apply(company: Company) -> None:
    by_type: dict[str, float] = {}
    for s in company.signals:
        by_type[s.type] = max(by_type.get(s.type, 0), signal_weight(s))
    miss = 1.0
    for w in by_type.values():
        miss *= 1 - min(w, 0.95)
    intent = 1 - miss
    families = {FAMILY.get(t, "pain") for t, w in by_type.items() if w >= 0.2}
    if len(families) >= 2:
        intent = min(1.0, intent + 0.1)
    fit = company.fit if company.fit is not None else 50
    reach = reachability(company)
    company.score = round(fit * (0.3 + 0.7 * intent) * reach, 1)
    company.primary_signal = max(by_type, key=by_type.get) if by_type else None
    if company.score >= 55 and len(families) >= 2:
        company.tier = "A"
    elif company.score >= 30:
        company.tier = "B"
    else:
        company.tier = "C"
