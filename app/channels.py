"""Каналы связи с лидом: что есть (мессенджеры, соцсети, LinkedIn, email, форма), ссылки и порядок ручной работы.

Порядок для ручной отправки: WhatsApp / Telegram → Facebook / Instagram → LinkedIn → email и форма.
"""
import re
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


def _slug(text: str | None) -> str:
    return re.sub(r"[^a-z]", "", (text or "").lower())


def _name_tokens(name: str | None) -> list[str]:
    """Части имени для сверки с адресом профиля: 'Marc Miller' → ['marc', 'miller']."""
    import unicodedata
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return [w for w in re.findall(r"[a-z]+", plain) if len(w) >= 3]


# Единые номера компаний и бесплатные линии: это колл-центр, а не личный WhatsApp владельца
CORPORATE_PREFIXES = (
    "9669", "966800",                                        # Саудовская Аравия: 9200…, 800…
    "1800", "1833", "1844", "1855", "1866", "1877", "1888",  # США и Канада: бесплатные
    "44800", "44808", "44300", "44303", "44330", "44345", "44370",  # Великобритания: 0800, 03…
    "611300", "611800", "6113",                              # Австралия: 1300, 1800, 13…
    "971600", "971800",                                      # ОАЭ
    "3531800", "3531850", "3531890",                         # Ирландия
    "49800", "33800", "34900", "39800", "31800", "651800",   # Германия, Франция, Испания, Италия, Нидерланды, Сингапур
)


def corporate_number(phone: str | None) -> bool:
    d = re.sub(r"\D", "", phone or "")
    return any(d.startswith(p) for p in CORPORATE_PREFIXES)


def available(c) -> list[dict]:
    """Все каналы лида по порядку приоритета. У LinkedIn без профиля — ссылка на поиск ЛПР."""
    from .messenger import social_matches_company
    b = c.brief or {}
    out: dict[str, dict] = {}
    socials = sorted(getattr(c, "socials", []), key=lambda s: getattr(s, "source_url", None) != "вручную")
    for s in socials:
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
    # Известные руководители (SEC Form D, бриф, сайт): с их именами сверяем профили, найденные на сайте
    named = [(p["name"], _name_tokens(p["name"])) for p in ppl] or ([(owner, _name_tokens(owner))] if owner else [])
    all_toks = [t for _, toks in named for t in toks]

    def who(handle: str | None) -> str | None:
        slug = _slug(handle)
        for name, toks in named:
            # совпадение по фамилии или по имени и фамилии; одного короткого имени мало
            if toks and (toks[-1] in slug and len(toks[-1]) >= 4 or sum(t in slug for t in toks) >= 2):
                return name
        return None

    if x_person:
        out["x"] = {"handle": x_person["name"], "url": x_person["twitter"], "person": True, "verified": True}
    else:
        for s in getattr(c, "socials", []):
            if s.kind == "x" and who(s.handle):
                out["x"] = {"handle": who(s.handle), "url": s.url or f"https://x.com/{s.handle.lstrip('@')}",
                            "person": True, "verified": True}
                break
    if li_person:
        out["linkedin"] = {"handle": li_person["name"], "url": li_person["linkedin"], "person": True, "verified": True}
    elif people:
        # Личный LinkedIn со страниц сайта: если руководители известны — берём профиль, совпавший с одним из них
        match = next((s for s in people if who(s.handle)), None)
        pick = match or people[0]
        out["linkedin"] = {"handle": (who(match.handle) if match else pick.handle), "person": True,
                           "url": pick.url or f"https://www.linkedin.com/{pick.handle}",
                           "verified": bool(match), "employee": bool(all_toks) and not match}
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
    manual = set((c.audit or {}).get("dm_manual") or [])  # мессенджер ЛПРа, который вы вставили вручную
    for k, ch in out.items():
        if k in ("linkedin", "x"):
            # профиль сотрудника (не совпал с известным основателем) — не ЛПР
            ch["dm"] = (bool(ch.get("person")) and "search/results" not in (ch.get("url") or "")
                        and not ch.get("employee"))
        elif k == "email":
            ch["dm"] = any(not ct.is_generic for ct in emails)
        elif k in manual:
            ch["dm"], ch["verified"] = True, True
        elif k == "telegram":
            ch["dm"] = True
            ch["verified"] = bool(who(ch["handle"]))
        elif k == "whatsapp":
            # колл-центры и бесплатные номера (800, 1300, 9200…) — не владелец
            ch["dm"] = small and not corporate_number(ch["handle"])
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
