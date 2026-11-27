"""Комплаенс-роутер: какой канал разрешён для страны лида.

Это карта рисков для прототипа, а не юридическая консультация.
"""
from .models import Company, Contact
from .utils import email_domain_matches

EMAIL_ALLOWED = {"US", "GB", "FR", "NL", "SE", "FI"}
EVIDENCE_REQUIRED = {"CA", "AU"}          # CASL / Spam Act: адрес должен быть опубликован открыто
EMAIL_BLOCKED = {"DE", "AT", "IT", "ES", "PL", "DK"}  # холодный email без согласия запрещён даже B2B

NOTES = {
    "US": "CAN-SPAM: реальный отправитель, почтовый адрес и отписка в каждом письме.",
    "GB": "PECR: писать только юрлицам (Ltd/PLC/LLP); ИП и партнёрства — нельзя без согласия.",
    "FR": "GDPR: LIA + ссылка на privacy notice; письмо должно касаться роли получателя.",
    "NL": "GDPR: LIA + privacy notice; ИП (eenmanszaak) — как физлицо.",
    "SE": "GDPR: LIA + privacy notice.",
    "FI": "GDPR: LIA + privacy notice; письмо по роли получателя.",
}

RULES_TABLE = [
    ("США", "можно", NOTES["US"]),
    ("Великобритания", "можно юрлицам", NOTES["GB"]),
    ("Франция, Нидерланды, Швеция, Финляндия", "можно с условиями", "LIA, privacy notice, релевантность роли"),
    ("Канада, Австралия", "только адрес, опубликованный на сайте", "храним URL-доказательство"),
    ("Германия, Австрия, Италия, Испания, Польша, Дания", "нельзя", "LinkedIn, партнёры, входящие"),
    ("Остальные страны", "ручная проверка", "правила не заданы"),
]


# Где по закону обязательно уведомление о данных (GDPR ст. 14 / UK GDPR): без опубликованной
# политики конфиденциальности автоматически писать туда нельзя — только вручную через LinkedIn.
NEEDS_PRIVACY_NOTICE = {"GB", "FR", "NL", "SE", "FI"}
NO_POLICY_NOTE = ("{cc}: нет опубликованной политики конфиденциальности (PRIVACY_URL) — в UK и ЕС писать "
                  "автоматически нельзя (GDPR ст. 14). Пока только LinkedIn вручную.")


def privacy_ready(channel: str = "email") -> bool:
    """Email: хватает уведомления в подписи. Мессенджеры: короткое сообщение его не вместит — нужна ссылка."""
    from .config import settings
    if settings.privacy_url:
        return True
    return channel == "email" and settings.inline_privacy


def decide(company: Company, contact: Contact | None) -> tuple[str, str]:
    cc = (company.country or "").upper()
    if not cc:
        return "manual", "Страна не определена — проверить вручную."
    if cc in EMAIL_BLOCKED:
        return "linkedin", f"{cc}: холодный email без согласия запрещён — только LinkedIn, партнёры, входящие."
    if cc in NEEDS_PRIVACY_NOTICE and not privacy_ready():
        return "linkedin", NO_POLICY_NOTE.format(cc=cc)
    if contact is None:
        form = (company.audit or {}).get("contact_form")
        if form and (cc in EMAIL_ALLOWED or cc in EVIDENCE_REQUIRED):
            return "form", f"Email на сайте нет, но есть форма обратной связи: {form} — отправить текст вручную."
        return "linkedin", "На сайте нет подходящего email — касание через LinkedIn."
    if contact.mx_ok is False:
        return "manual", "У домена нет MX-записи — адрес, скорее всего, не принимает почту."
    if cc in EVIDENCE_REQUIRED:
        if contact.source_url and email_domain_matches(contact.email, company.domain):
            return "email", (f"{cc}: адрес опубликован на сайте компании ({contact.source_url}) — "
                             "сохранено как доказательство «conspicuous publication».")
        return "linkedin", f"{cc}: нет доказательства, что адрес опубликован открыто."
    if cc in EMAIL_ALLOWED:
        return "email", NOTES[cc]
    return "manual", f"{cc}: правила для страны не заданы — проверить с юристом."
