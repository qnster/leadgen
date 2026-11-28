"""Ниши: справочник из profile/niches.json, распознавание ниши компании и приоритет ниши.

Ниша влияет на три вещи: порядок обработки (сначала выгодные ниши), квоты сбора малого бизнеса
и итоговый балл лида (множитель веса ниши × коэффициент, выученный по реальным ответам).
"""
import json
import re

from .config import BASE_DIR

_PATH = BASE_DIR / "profile" / "niches.json"
_cache: dict = {"mtime": None, "data": None}


def _load() -> dict:
    mtime = _PATH.stat().st_mtime
    if _cache["mtime"] != mtime:
        data = json.loads(_PATH.read_text(encoding="utf-8"))
        by_id = {n["id"]: n for n in data["niches"]}
        osm = {}
        for n in data["niches"]:
            for tag in n.get("osm", []):
                osm[tag] = n["id"]
        yc = {}
        for n in data["niches"]:
            for key in n.get("yc", []):
                yc.setdefault(key.lower(), n["id"])
        _cache.update(mtime=mtime, data={"list": data["niches"], "by_id": by_id, "osm": osm, "yc": yc})
    return _cache["data"]


def all_niches() -> list[dict]:
    return _load()["list"]


def get(niche_id: str | None) -> dict | None:
    return _load()["by_id"].get(niche_id or "")


def label(niche_id: str | None) -> str:
    n = get(niche_id)
    return n["label"] if n else "—"


def base_weight(niche_id: str | None) -> float:
    n = get(niche_id)
    return float(n.get("weight", 1.0)) if n else 0.9


def osm_plan() -> list[tuple[str, int, str]]:
    """(категория OSM, сколько брать на город, ниша) — только ниши с ненулевой квотой."""
    out = []
    for n in all_niches():
        cap, tags = int(n.get("osm_cap") or 0), n.get("osm", [])
        if cap <= 0 or not tags:
            continue
        per_tag = max(5, -(-cap // len(tags)))  # квота ниши делится между её категориями
        out += [(tag, per_tag, n["id"]) for tag in tags]
    return out


def from_osm(category: str | None) -> str | None:
    return _load()["osm"].get(category or "")


def from_yc(detail: dict | None) -> str | None:
    """Ниша стартапа YC по подотрасли, тегам и отрасли (в таком порядке точности)."""
    d = detail or {}
    yc = _load()["yc"]
    sub = (d.get("subindustry") or "").lower()
    if sub in yc:
        return yc[sub]
    for tag in d.get("tags") or []:
        if tag.lower() in yc:
            return yc[tag.lower()]
    ind = (d.get("industry") or "").lower()
    return yc.get(ind)


def from_text(text: str, groups: tuple[str, ...] | None = None) -> str | None:
    """Ниша по словам в описании: побеждает ниша с наибольшим числом совпадений."""
    t = (text or "").lower()
    if not t:
        return None
    best, hits = None, 0
    for n in all_niches():
        if groups and n["group"] not in groups:
            continue
        h = sum(1 for kw in n.get("match", []) if re.search(r"\b" + re.escape(kw), t))
        if h > hits:
            best, hits = n["id"], h
    return best


def guess(company, fresh: bool = False) -> str | None:
    """Ниша до AI-анализа (для порядка обработки) или если AI её не вернул.
    fresh=True — пересчитать по данным, не глядя на уже сохранённую нишу."""
    if not fresh and company.niche and get(company.niche):
        return company.niche
    brief = company.brief or {}
    if brief.get("niche") and get(brief["niche"]):
        return brief["niche"]
    smb = company.source in ("osm", "places")
    local = (company.audit or {}).get("local") or {}
    if local.get("category"):
        n = from_osm(local["category"])
        if n:
            return n
    # Сайт кафе на Wix/Bolt — не продукт с пользователями: «перенос с no-code» только для стартапов
    if not smb and any(s.type == "nocode_platform" for s in company.signals):
        return "nocode_rescue"
    for s in company.signals:
        if s.type == "yc_startup":
            n = from_yc(s.detail)
            if n:
                return n
        if s.type == "funding_round" and (s.detail or {}).get("sector"):
            n = from_text(s.detail["sector"], ("startup", "partner", "excluded"))
            if n:
                return n
    # Текст: отрасль и описание от AI, тексты вакансий (Hacker News), приложения из App Store, название
    parts = [brief.get("industry"), brief.get("summary"), company.name]
    for s in company.signals:
        d = s.detail or {}
        parts += [d.get("text", "")[:600], d.get("genre"), d.get("app"), d.get("sector")]
    text = " ".join(str(x) for x in parts if x)
    preferred = ("smb", "partner", "excluded") if smb else ("startup", "partner", "excluded")
    return from_text(text, preferred) or from_text(text)


def prompt_list() -> str:
    return "\n".join(f'- "{n["id"]}": {n["label"]} (e.g. {", ".join(n.get("match", [])[:6])})'
                     for n in all_niches())
