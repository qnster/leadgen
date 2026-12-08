"""Каналы связи с лидом: что есть (мессенджеры, соцсети, LinkedIn, email, форма), ссылки и порядок ручной работы.

Порядок для ручной отправки: WhatsApp / Telegram → Facebook / Instagram → LinkedIn → email и форма.
"""
from urllib.parse import quote

CHANNELS = {
    "whatsapp": {"label": "WhatsApp", "short": "WA", "color": "#25D366", "group": 0},
    "telegram": {"label": "Telegram", "short": "TG", "color": "#229ED9", "group": 0},
    "facebook": {"label": "Facebook", "short": "f", "color": "#1877F2", "group": 1},
    "instagram": {"label": "Instagram", "short": "IG", "color": "#E1306C", "group": 1},
    "linkedin": {"label": "LinkedIn", "short": "in", "color": "#0A66C2", "group": 2},
    "x": {"label": "X (Twitter)", "short": "X", "color": "#111827", "group": 2},
    "email": {"label": "Email", "short": "@", "color": "#475569", "group": 3},
    "form": {"label": "Форма на сайте", "short": "✎", "color": "#7C3AED", "group": 3},
}
ORDER = list(CHANNELS)


def _social_url(kind: str, s) -> str:
    h = (s.handle or "").strip()
    if kind == "whatsapp":
        return f"https://wa.me/{''.join(ch for ch in h if ch.isdigit())}"
    if kind == "telegram":
        return f"https://t.me/{h.lstrip('@')}"
    if kind == "facebook":
        return f"https://m.me/{h}"
    if kind == "instagram":
        return f"https://ig.me/m/{h}"
    return s.url or h


def available(c) -> list[dict]:
    """Все каналы лида по порядку приоритета. У LinkedIn без профиля — ссылка на поиск ЛПР."""
    from .messenger import social_matches_company
    b = c.brief or {}
    out: dict[str, dict] = {}
    for s in getattr(c, "socials", []):
        if s.kind in ("whatsapp", "telegram", "facebook", "instagram") and s.kind not in out:
            try:
                if not social_matches_company(s, c):
                    continue
            except Exception:
                pass
            out[s.kind] = {"handle": s.handle, "url": _social_url(s.kind, s)}
    from .people import people_of
    ppl = people_of(c)
    li_person = next((p for p in ppl if p.get("linkedin")), None)
    x_person = next((p for p in ppl if p.get("twitter")), None)
    people = [s for s in getattr(c, "socials", []) if s.kind == "linkedin" and "in/" in (s.handle or "")]
    owner = b.get("owner_name") or (ppl[0]["name"] if ppl else None)
    brand = b.get("brand_name") or c.name or c.domain
    if x_person:
        out["x"] = {"handle": x_person["name"], "url": x_person["twitter"]}
    if li_person:
        out["linkedin"] = {"handle": li_person["name"], "url": li_person["linkedin"], "person": True}
    elif people:
        out["linkedin"] = {"handle": people[0].handle, "url": people[0].url or f"https://www.linkedin.com/{people[0].handle}",
                           "person": True}
    else:
        q = f"{owner or ''} {brand} {'' if owner else 'founder'}".strip()
        out["linkedin"] = {"handle": owner or "поиск ЛПР", "person": bool(owner),
                           "url": "https://www.linkedin.com/search/results/people/?keywords=" + quote(q)}
    emails = [ct for ct in getattr(c, "contacts", []) if ct.mx_ok is not False]
    emails.sort(key=lambda ct: ct.is_generic)
    if emails:
        out["email"] = {"handle": emails[0].email, "url": f"mailto:{emails[0].email}",
                        "all": [ct.email for ct in emails[:3]]}
    if (c.audit or {}).get("contact_form"):
        out["form"] = {"handle": "форма", "url": c.audit["contact_form"]}
    # Контакт именно ЛПРа: личный LinkedIn/X, личный email, Telegram; WhatsApp — у небольшого бизнеса
    # (номер обычно у владельца). Страницы компании в Facebook/Instagram и общие адреса — не ЛПР.
    small = (c.niche or "").startswith("smb_") or ((c.brief or {}).get("size_guess") or "") in ("1-10", "11-50")
    for k, ch in out.items():
        if k in ("linkedin", "x"):
            ch["dm"] = bool(ch.get("person")) and "search/results" not in (ch.get("url") or "")
        elif k == "email":
            ch["dm"] = any(not ct.is_generic for ct in emails)
        elif k == "telegram":
            ch["dm"] = True
        elif k == "whatsapp":
            ch["dm"] = small
        else:
            ch["dm"] = False
    return [{"kind": k, **CHANNELS[k], **out[k]} for k in ORDER if k in out]


DM_SOCIAL = ("whatsapp", "telegram", "linkedin", "x")


def has_dm(chs: list[dict]) -> bool:
    """Есть прямой контакт ЛПРа в соцсети или мессенджере: личный LinkedIn или X, Telegram, WhatsApp
    владельца небольшого бизнеса. Личный email сюда не входит — такие лиды не попадают в ручные задачи."""
    return any(ch.get("dm") and ch["kind"] in DM_SOCIAL for ch in chs)


def priority_group(chs: list[dict]) -> int:
    """0 — есть WhatsApp/Telegram, 1 — Facebook/Instagram, 2 — известный ЛПР в LinkedIn, 3 — email/форма, 4 — только поиск."""
    kinds = {c["kind"]: c for c in chs}
    if "whatsapp" in kinds or "telegram" in kinds:
        return 0
    if "facebook" in kinds or "instagram" in kinds:
        return 1
    if kinds.get("linkedin", {}).get("person") or "x" in kinds:
        return 2
    if "email" in kinds or "form" in kinds:
        return 3
    return 4


def mailto(email: str, subject: str | None, body: str | None) -> str:
    return f"mailto:{email}?subject={quote(subject or '')}&body={quote(body or '')}"
