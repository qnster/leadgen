"""Перенос проанализированных лидов между базами (компьютер → сервер) без повторного AI-анализа."""
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns
from .models import KV, Company, Contact, Signal, Social

FIELDS = ["name", "country", "source", "status", "fit", "fit_reason", "score", "tier", "primary_signal", "brief",
          "channel", "compliance_note", "audit", "page_text", "niche", "campaign"]


def _dt(v):
    return v.isoformat() if isinstance(v, datetime) else v


def export_company(c: Company) -> dict:
    data = {f: getattr(c, f) for f in FIELDS}
    data["domain"] = c.domain
    data["page_text"] = (c.page_text or "")[:15000]
    data["signals"] = [{"type": s.type, "title": s.title, "detail": s.detail, "evidence_url": s.evidence_url,
                        "strength": s.strength, "detected_at": _dt(s.detected_at)} for s in c.signals]
    data["contacts"] = [{"email": ct.email, "name": ct.name, "role": ct.role, "source_url": ct.source_url,
                         "mx_ok": ct.mx_ok, "is_generic": ct.is_generic} for ct in c.contacts]
    data["socials"] = [{"kind": s.kind, "handle": s.handle, "url": s.url, "source_url": s.source_url}
                       for s in c.socials]
    return data


def _add_signal(db: Session, c: Company, s: dict) -> None:
    det = s.get("detected_at")
    db.add(Signal(company_id=c.id, type=s["type"], title=(s.get("title") or "")[:500], detail=s.get("detail"),
                  evidence_url=s.get("evidence_url"), strength=s.get("strength") or 0.5,
                  detected_at=datetime.fromisoformat(det) if det else None))


def _merge_camp(c: Company, it: dict) -> bool:
    """Дополняет карточку лида кампании: контакты, описание, тексты. Ваши отметки и добавленные контакты не трогает."""
    from .texts import clean
    new = (it.get("audit") or {}).get("camp") or {}
    camp = dict((c.audit or {}).get("camp") or {})
    before = dict(camp)
    for f in ("about", "head"):
        if new.get(f):
            camp[f] = new[f]
    if new.get("texts"):
        camp["texts"] = clean(new["texts"])
    if new.get("contacts"):
        mine = [x for x in camp.get("contacts") or [] if x.get("source") == "вручную"]
        have = {(x["kind"], x["value"]) for x in mine}
        camp["contacts"] = mine + [x for x in new["contacts"] if (x["kind"], x["value"]) not in have]
    if new.get("socials"):
        camp["socials"] = {**new["socials"], **(camp.get("socials") or {})}
    if new.get("size") and not camp.get("size"):
        camp.update({k: new[k] for k in ("size", "size_mid", "size_url") if k in new})
    checks = dict(camp.get("checks") or {})
    if (new.get("checks") or {}).get("contact") == "named" and checks.get("contact") in (None, "generic"):
        camp["checks"] = {**checks, "contact": "named"}
    if camp == before:
        return False
    c.audit = {**(c.audit or {}), "camp": camp}
    from .collectors.tr_logistics import reject, size_ok
    if c.campaign not in ("tr_finike","tr_kumluca","tr_demre","tr_kemer") and size_ok(camp) is False:
        reject(c, f"Размер вне 20–400: {camp['size']} чел.")
    return True


def _save_images(db: Session, images: dict[str, str]) -> None:
    import base64
    from sqlalchemy import delete
    for name, data in images.items():
        assert re.fullmatch(r"[a-z0-9-]{1,60}", name) and base64.b64decode(data)[8:12] == b"WEBP"
    db.execute(delete(KV).where(KV.key.like("about:img:%")))
    for name, data in images.items():
        db.merge(KV(key=f"about:img:{name}", value={"webp": data}))


def _save_video(db: Session, v: dict) -> None:
    """Обучающее видео: {mp4, cover} в base64. Описание отдельно от файла, чтобы страница не тянула мегабайты."""
    import base64
    import hashlib
    raw = base64.b64decode(v["mp4"])
    assert raw[4:8] == b"ftyp" and len(raw) <= 20 * 1024 * 1024 and v["cover"].startswith("data:image/")
    db.merge(KV(key="about:video:data", value={"mp4": v["mp4"]}))
    db.merge(KV(key="about:video", value={"v": hashlib.sha256(raw).hexdigest()[:12], "cover": v["cover"]}))


def _save_offers(db: Session, offers: list[dict]) -> None:
    """Заменяет весь список: [{id, name: {ru, en, tr}, cover, files: {язык: {name, pdf}}}], pdf в base64."""
    import base64
    from sqlalchemy import delete
    for o in offers:
        assert re.fullmatch(r"[a-z0-9-]{1,40}", o["id"]) and o["cover"].startswith("data:image/")
        for lang, f in o["files"].items():
            assert re.fullmatch(r"[a-z]{2}", lang) and re.fullmatch(r"[\w.-]{1,80}\.pdf", f["name"], re.A) and base64.b64decode(f["pdf"]).startswith(b"%PDF")
    db.execute(delete(KV).where(KV.key.like("offer:%")))
    for o in offers:
        for lang, f in o["files"].items():
            db.merge(KV(key=f"offer:{o['id']}:{lang}", value={"name": f["name"], "pdf": f["pdf"]}))
    db.merge(KV(key="offers", value=[{"id": o["id"], "name": o["name"], "cover": o["cover"],
                                      "files": {k: f["name"] for k, f in o["files"].items()}} for o in offers]))


def import_companies(db: Session, items: list[dict]) -> dict:
    """Новые компании создаёт, а уже проанализированные на сервере не трогает."""
    from .collectors.common import is_suppressed
    stats = {"created": 0, "updated": 0, "skipped": 0}
    for it in items:
        if isinstance(it.get("i18n"), dict):                    # переводы данных для менеджеров, не лид
            from .i18n import merge
            merge(db, it["i18n"])
            continue
        if isinstance(it.get("about"), dict):                   # материалы вкладки «О компании»
            db.merge(KV(key="about", value=it["about"]))
            if isinstance(it.get("images"), dict):              # экраны из примеров работ: {имя: webp в base64}
                _save_images(db, it["images"])
            continue
        if isinstance(it.get("infra"), dict):                   # вкладка «Инфраструктура»
            urls = [x.get("url") for p in it["infra"]["projects"] for x in [*p["links"], *p["parts"]] if x.get("url")]
            if not all(u.startswith(("https://", "http://localhost:")) for u in urls):
                raise ValueError("В описании инфраструктуры есть неправильная ссылка")
            if not all(v.startswith("data:image/") for v in it["infra"].get("icons", {}).values()):
                raise ValueError("В описании инфраструктуры есть неправильная иконка")
            db.merge(KV(key="infra", value=it["infra"]))
            continue
        if isinstance(it.get("video"), dict):                   # обучающее видео вкладки «О компании»
            _save_video(db, it["video"])
            continue
        if isinstance(it.get("offers"), list):                  # PDF вкладки «Коммерческие предложения»
            _save_offers(db, it["offers"])
            continue
        domain = (it.get("domain") or "").lower()
        if not domain or is_suppressed(db, domain):
            stats["skipped"] += 1
            continue
        c = db.scalar(select(Company).where(Company.domain == domain).execution_options(include_archived=True))
        if c is not None and not c.archived_at and c.campaign and c.campaign == it.get("campaign") \
                and c.status == "linkedin_task":      # лид кампании ещё в работе: добавляем только новые поводы
            enriched = _merge_camp(c, it)
            have = {(s.type, s.evidence_url) for s in c.signals}
            new = [s for s in it.get("signals", []) if (s["type"], s.get("evidence_url")) not in have]
            for s in new:
                if s["type"] == "hiring_any":          # счётчик вакансий один: заменяем старый
                    for old in [o for o in c.signals if o.type == "hiring_any"]:
                        db.delete(old)
                _add_signal(db, c, s)
            db.flush()
            db.refresh(c, ["signals"])
            campaigns.apply(c)
            db.commit()
            stats["updated" if new or enriched else "skipped"] += 1
            continue
        if c is not None and (c.archived_at or c.fit is not None or c.status not in ("new", "enriched")):
            stats["skipped"] += 1
            continue
        if c is None:
            c = Company(domain=domain)
            db.add(c)
            stats["created"] += 1
        else:
            stats["updated"] += 1
        for f in FIELDS:
            if f in it:
                setattr(c, f, it[f])
        if c.status == "queued":       # черновики писем не переносим: на сервере LinkedIn-задача
            c.status = "linkedin_task"
        db.flush()
        have_sig = {(s.type, s.evidence_url) for s in c.signals}
        for s in it.get("signals", []):
            if (s["type"], s.get("evidence_url")) in have_sig:
                continue
            _add_signal(db, c, s)
        have_ct = {ct.email for ct in c.contacts}
        for ct in it.get("contacts", []):
            if ct["email"] not in have_ct and not is_suppressed(db, ct["email"]):
                db.add(Contact(company_id=c.id, **ct))
        have_so = {(s.kind, s.handle) for s in c.socials}
        for s in it.get("socials", []):
            if (s["kind"], s["handle"]) not in have_so:
                db.add(Social(company_id=c.id, **s))
        db.commit()
    return stats
