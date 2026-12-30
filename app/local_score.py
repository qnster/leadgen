"""Сила местного бизнеса (Finike, Kumluca, Demre, Kemer). У отеля или теплицы почти не бывает вакансий и новостей,
поэтому считаем то, что видно у всех: размер, где болит, деньги, подходит ли отрасль и можно ли связаться."""
import re

LOCAL = ("tr_finike", "tr_kumluca", "tr_demre", "tr_kemer")
MAX = {"size": 25, "pain": 30, "money": 15, "niche": 15, "contact": 15}
NAMES = {"size": "Размер", "pain": "Где болит", "money": "Реклама и соцсети", "niche": "Отрасль", "contact": "Контакт"}
HOW = {"size": "сотрудники, звёзды отеля, число отзывов на Картах", "pain": "жалобы клиентов, доля плохих оценок, вакансии, заявки вручную, нет сайта",
       "money": "реклама в Google и Facebook, посты за 30 дней", "niche": "отели, туризм, медицина, экспорт, стройка — больше всего",
       "contact": "мобильный, почта, имя руководителя"}
OPS = ("не отвечают", "потеряли заказ или бронь", "путаница между сотрудниками", "задержки")
STAFF = ((200, 25), (50, 20), (20, 15), (10, 7))
FLOW = ((2000, 14), (1000, 11), (500, 8), (200, 5), (50, 2))            # отзывов на Картах: сколько людей проходит через бизнес
# Насколько наши услуги подходят: много заявок, брони, отгрузок и документов — 15; мелкая торговля — 4
NICHE = (
    (15, "отели, туризм, медицина, экспорт, стройка", r"\b(otel\w{0,3}|hotels?|resort|tatil koyu|holiday|seyahat|travel|tours?|turu|gezi acentesi|turizm|arac kiralama|rent ?a ?car|araba kiralama|oto kiralama|car rental|"
         r"klini\w*|clinic|poliklini\w*|hastane\w*|hospital|dis hekimi|dentist|tip merkezi|medical|ihracat|export|paketleme|packing|narenciye|toptan\w*|wholesale|lojistik|nakliy\w*|"
         r"logistics|shipping|insaat|construction|yapi firmasi|contractor|muteahhit|fabrika|factory|uretici|manufacturer|soguk hava|cold storage|marina|kolej|college)\b"),
    (11, "производство, жильё, услуги с заявками", r"\b(fide\w*|sera\w*|greenhouse|nursery|tarim|agro|zirai|agricult\w*|gubre|fertilizer|beton|concrete|hafriyat|mobilya|furniture|aluminyum|pvc|"
         r"emlak|gayrimenkul|real estate|apart\w*|villa\w*|bungalov\w*|dalis|diving|yat|yacht|tekne|boat|oto servis|auto repair|car repair|servis\w*|\w*okul\w*|school|kurs\w*|"
         r"dugun|wedding|event|sigorta|insurance|muhasebe|musavir|accountant|elektrik|tesisat|plumb\w*|yapi market|building materials|galeri|car dealer)\b"),
    (8, "кафе, рестораны, пансионы", r"\b(restoran\w*|restaurant|lokanta|kafe|cafe|coffee|pansiyon|guest ?house|pension|kamp\w*|camp\w*|bar|pub|veteriner\w*|veterinar\w*|spor|gym|fitness|spa|hamam)\b"),
)


# О таких бизнесах отзывов не пишут, а людей и документов там много. Оценка по формату, поэтому баллов немного
B2B = re.compile(r"\b(ihracat\w*|export|paketleme\w*|packing|narenciye|lojistik|logistics|fabrika\w*|factory|uretici\w*|manufacturer|soguk hava|cold storage|"
                 r"beton\w*|concrete|insaat\w*|construction|toptan\w*|wholesale|fide\w*)\b")


def _step(value, table) -> int:
    return next((p for limit, p in table if (value or 0) >= limit), 0)


def niche(name: str, category: str) -> tuple[int, str]:
    """Категория Google точнее названия: «Hotel Cafe» с категорией «Kafe» остаётся кафе."""
    from .collectors.tr_logistics import fold                   # здесь, а не сверху: иначе модули ссылаются друг на друга по кругу
    for text in (fold(category), fold(name)):
        for points, label, pat in NICHE:
            if text and re.search(pat, text):
                return points, label
    return 4, "торговля и другое"


def size(d: dict, name: str = "") -> tuple[int, str]:
    m, found = d.get("maps") or {}, []
    if d.get("size_mid"):
        found.append((_step(d["size_mid"], STAFF), f"Сотрудников: {d.get('size') or d['size_mid']}"))
    est = max([x for x in (d.get("size_estimate"), d.get("turnover_staff_equivalent")) if type(x) in (int, float)] or [0])
    if est:
        found.append((min(18, _step(est, STAFF)), "Размер по выручке, оценка"))
    if m.get("stars"):
        found.append(({5: 20, 4: 14, 3: 7}.get(m["stars"], 2), f"Отель {m['stars']}★"))
    if d.get("scale_level"):
        found.append(({1: 9, 2: 13, 3: 17}.get(d["scale_level"], 0), "Крупный формат по описанию"))
    n = ((d.get("facts") or {}).get("reviews") or {}).get("review_count")
    if type(n) is int and _step(n, FLOW):
        found.append((_step(n, FLOW), f"Поток клиентов: {n} отзывов на Картах"))
    from .collectors.tr_logistics import fold
    if B2B.search(fold(f"{name} {d.get('google_category') or ''}")):
        found.append((10, "Производство, опт или стройка: обычно от 10 человек, оценка"))
    if not found:
        return 0, ""
    found.sort(key=lambda x: -x[0])
    extra = 3 if len(found) > 1 and found[1][0] >= 5 else 0              # два независимых признака надёжнее одного
    return min(MAX["size"], found[0][0] + extra), found[0][1]


def pain(company, d: dict, reasons: list, labels: dict) -> list[tuple[str, int]]:
    """Где болит. Берём самое сильное и немного добавляем за остальное, чтобы мелочи не обгоняли настоящую жалобу."""
    facts, m, out = d.get("facts") or {}, d.get("maps") or {}, []
    for w, s in reasons[:2]:
        out.append((labels.get(s.type, s.type), round(min(100, w) * .3)))
    r = facts.get("reviews") or {}
    ops = max((r.get("about") or {}).get(k, 0) for k in OPS)       # в одном отзыве бывает две темы: не складываем
    if ops and not any(s.type == "ops_complaints" for _, s in reasons):
        out.append((f"Жалобы на работу с клиентами за год: {ops}", 24 if ops >= 5 else 18 if ops >= 3 else 12 if ops == 2 else 6))
    dist = m.get("dist") or []
    total = sum(dist)
    if total >= 30:
        bad = sum(dist[:2]) / total
        p = 10 if bad >= .2 else 7 if bad >= .12 else 4 if bad >= .07 else 0
        if p:
            out.append((f"Недовольных клиентов: {round(bad * 100)}% из {total}", p))
    n = r.get("review_count") or 0
    if not m.get("site") and company.domain.endswith(".unresolved") and n >= 100:
        out.append(("Клиентов много, а сайта нет", 9))
    elif (facts.get("intake") or {}).get("v") is True and not m.get("booking"):
        out.append(("Заявки только через WhatsApp или форму", 6))
    out = [x for x in out if x[1] > 0]
    out.sort(key=lambda x: -x[1])
    lines, left = [], MAX["pain"]
    for i, (label, p) in enumerate(out):
        p = min(left, p if i == 0 else round(p * .5))
        if p > 0:
            lines.append((label, p))
            left -= p
    return lines


def contact(d: dict) -> tuple[int, str]:
    rows, level = d.get("contacts") or [], (d.get("checks") or {}).get("contact")
    digits = [re.sub(r"\D", "", str(x.get("value") or ""))[-10:] for x in rows if x.get("kind") in ("phone", "whatsapp")]
    mobile, mail = any(x.startswith("5") for x in digits), any(x.get("kind") == "email" for x in rows)
    p = (8 if mobile else 5 if digits else 0) + (3 if mail else 0) + (4 if level in ("named", "personal") else 0)
    what = ["мобильный" if mobile else "городской телефон" if digits else "", "почта" if mail else "", "имя руководителя" if level in ("named", "personal") else ""]
    return min(MAX["contact"], p), ", ".join(x for x in what if x)


def breakdown(company, d: dict, f: dict, reasons: list, labels: dict, big_ads: bool) -> tuple[dict, list]:
    parts, lines = dict.fromkeys(MAX, 0), []
    parts["size"], why = size(d, company.name or "")
    if parts["size"]:
        lines.append((why, parts["size"]))
    hurt = pain(company, d, reasons, labels)
    parts["pain"] = sum(p for _, p in hurt)
    lines += hurt
    ads = 12 if big_ads else 9 if f["ads_meta"]["v"] is True or f["ads_google"]["v"] is True else 0
    if ads:
        lines.append(("Платят за рекламу", ads))
    social = 3 if f["social_active"]["v"] is True else 0
    if social:
        lines.append(("Посты в соцсетях за 30 дней", social))
    parts["money"] = ads + social
    parts["niche"], why = niche(company.name or "", d.get("google_category") or "")
    lines.append(("Отрасль: " + why, parts["niche"]))
    parts["contact"], why = contact(d)
    if parts["contact"]:
        lines.append(("Контакт: " + why, parts["contact"]))
    return parts, lines
