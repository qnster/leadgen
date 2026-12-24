"""Скоринг лида = соответствие ICP × сила сигналов (с затуханием) × достижимость × приоритет ниши.

- Каждый тип сигнала затухает со своим «периодом полураспада»: запрос на подрядчика устаревает за дни,
  вакансия — за месяц, раунд — за 2–3 месяца, видимые проблемы (плохие отзывы, медленный сайт) не устаревают.
- Несколько независимых сигналов складываются как вероятности (1 - Π(1 - w)) и дают бонус,
  если они из разных «семейств» (явная потребность / деньги / видимая боль).
- Достижимость: личный email лучше общего, форма и мессенджер — хуже, только LinkedIn — ещё хуже.
- Приоритет ниши: стартовый вес из profile/niches.json × коэффициент, выученный по реальным ответам
  (learning.py). Пока ответов мало, работает стартовый вес.
"""
from . import learning, niches
from .models import Company
from .utils import utcnow

HALF_LIFE_DAYS = {"freelancer_request": 10, "hiring_devs": 30, "funding_round": 75, "yc_startup": 120,
                  "engaged": 7}
FAMILY = {
    "freelancer_request": "need", "hiring_devs": "need", "engaged": "need",
    "funding_round": "money", "yc_startup": "money", "multi_location": "money",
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


QUALITY = {"A": "Горячий", "B": "Тёплый", "C": "Холодный"}
# Маленькие компании и основатели отвечают заметно чаще (Belkins 2025: 0,72% у 0–10 человек против 0,22% у 10 000+)
SIZE_FACTOR = {"1-10": 1.1, "11-50": 1.05, "51-200": 1.0, "201-1000": 0.85, "1000+": 0.6, "unknown": 1.0}
FAMILY_LABELS = {"need": "явная потребность", "money": "есть деньги", "pain": "видимая проблема"}


def priority_key(company: Company) -> tuple:
    """Порядок работы: сначала A, внутри уровня — по баллу."""
    return ({"A": 0, "B": 1, "C": 2}.get(company.tier or "C", 3), -(company.score or 0))


def niche_priority(company: Company) -> tuple[float, float, float]:
    """(итоговый множитель, стартовый вес ниши, выученный коэффициент)."""
    base = niches.base_weight(company.niche or niches.guess(company))
    learned, _ = learning.company_mult(company)
    return max(0.3, min(1.8, base * learned)), base, learned


def explain(company: Company) -> list[str]:
    """Человеческое объяснение балла для карточки лида."""
    if company.campaign:
        from . import campaigns
        if campaigns.get(company.campaign):
            return [f"{label}: +{pts}" for label, pts in campaigns.breakdown(company)["lines"]]
    s = (company.audit or {}).get("score")
    if not s:
        return []
    reach = {1.0: "личный email", 0.9: "общий email", 0.85: "Telegram/WhatsApp",
             0.75: "форма или Instagram/Facebook", 0.6: "только LinkedIn"}.get(s["reach"], str(s["reach"]))
    out = [f"Соответствие профилю клиента: {s['fit']}/100",
           f"Сила сигналов: {round(s['intent'] * 100)}%"
           + (f" ({', '.join(FAMILY_LABELS.get(f, f) for f in s['families'])})" if s["families"] else ""),
           f"Как связаться: {reach}"]
    if s.get("niche"):
        line = f"Ниша: {niches.label(s['niche'])} — приоритет ×{s.get('niche_weight', 1):.2f}"
        if abs(s.get("learned", 1) - 1) >= 0.05:
            line += f", по реальным ответам ×{s['learned']:.2f}"
        out.append(line)
    if len(s["families"]) >= 2:
        out.append("Бонус: сигналы разных типов подтверждают друг друга")
    if company.engaged_at:
        out.append(f"Проявил интерес: смотрел наш аудит или прототип {company.engaged_at:%d.%m %H:%M} UTC")
    return out


IGNORED_SIGNALS = {"yc_startup"}  # источник YC отключён — его сигнал в балл не идёт


def apply(company: Company) -> None:
    if company.campaign:                  # у кампаний своя шкала
        from . import campaigns
        if campaigns.get(company.campaign):
            campaigns.apply(company)
            return
    ai_niche = (company.brief or {}).get("niche")
    if ai_niche and niches.get(ai_niche):
        company.niche = ai_niche          # ниша от AI-анализа надёжнее догадки
    else:
        company.niche = niches.guess(company, fresh=True)
    by_type: dict[str, float] = {}
    for s in company.signals:
        if s.type in IGNORED_SIGNALS:
            continue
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
    prio, base, learned = niche_priority(company)
    size = SIZE_FACTOR.get((company.brief or {}).get("size_guess") or "unknown", 1.0)
    company.score = round(fit * (0.3 + 0.7 * intent) * reach * prio * size, 1)
    audit = dict(company.audit or {})
    audit["score"] = {"fit": fit, "intent": round(intent, 2), "reach": reach, "families": sorted(families),
                      "niche": company.niche, "niche_weight": round(base, 2), "learned": round(learned, 2),
                      "signals": {t: round(w, 2) for t, w in sorted(by_type.items(), key=lambda x: -x[1])}}
    company.audit = audit
    company.primary_signal = max(by_type, key=by_type.get) if by_type else None
    if company.score >= 55 and len(families) >= 2:
        company.tier = "A"
    elif company.score >= 30:
        company.tier = "B"
    else:
        company.tier = "C"
