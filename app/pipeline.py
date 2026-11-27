"""Конвейер: сбор сигналов -> обогащение -> AI-бриф -> скоринг -> комплаенс -> черновик письма."""
import threading
import traceback

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ai, compliance, enrich, outreach, scoring
from .collectors import appstore, funding, hn, jobs, local_business, tenders, yc
from .collectors.common import is_suppressed
from .config import settings
from .db import SessionLocal
from .models import Company, Contact, Message, RunLog, Tender
from .utils import utcnow

_lock = threading.Lock()

RUN_KINDS = {
    "collect_appstore": "Сигналы: App Store",
    "collect_jobs": "Сигналы: вакансии",
    "collect_funding": "Сигналы: инвестраунды (SEC)",
    "collect_tenders": "Тендеры",
    "collect_hn": "Сигналы: Hacker News (вакансии, запросы на подрядчика)",
    "rescore": "Пересчитать качество лидов",
    "collect_yc": "Сигналы: стартапы YC, которые нанимают",
    "collect_local": "Малый бизнес (карты)",
    "messenger": "Мессенджеры: диалоги, отправка, ответы",
    "tick": "Текущая работа: мессенджеры, отправка, ответы",
    "auto": "Авто (по расписанию)",
    "process": "Обработка новых компаний",
    "send": "Отправка писем",
    "poll": "Проверка входящих",
    "full": "Полный цикл",
}


def pick_contact(db: Session, company: Company) -> Contact | None:
    usable = [c for c in company.contacts if c.mx_ok is not False and not is_suppressed(db, c.email)]
    usable.sort(key=lambda c: (c.is_generic, c.id or 0))  # сначала личные адреса
    return usable[0] if usable else None


def draft_first_email(db: Session, company: Company, contact: Contact) -> Message:
    brief = company.brief or {}
    _, cases = ai.load_profile()
    case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
    email = ai.write_email(company, contact, brief, case, company.tier or "B")
    verdict = ai.judge(email, brief, case)
    ok = bool(verdict.get("pass")) and int(verdict.get("score", 0)) >= settings.judge_threshold
    if not ok and settings.ai_enabled:  # одна попытка исправить письмо по замечаниям проверяющего
        retry = ai.write_email(company, contact, brief, case, company.tier or "B", feedback=verdict.get("issues"))
        verdict2 = ai.judge(retry, brief, case)
        if int(verdict2.get("score", 0)) > int(verdict.get("score", 0)):
            email, verdict = retry, verdict2
            ok = bool(verdict.get("pass")) and int(verdict.get("score", 0)) >= settings.judge_threshold
    msg = Message(company_id=company.id, contact_id=contact.id, step=1,
                  subject=(email.get("subject") or "")[:300], body=email.get("body", ""),
                  model=email.get("model"), judge_score=int(verdict.get("score", 0)),
                  judge_notes="; ".join(verdict.get("issues", [])),
                  status="approved" if (settings.auto_approve and ok) else "draft",
                  signal_type=company.primary_signal, due_at=utcnow())
    db.add(msg)
    return msg


def process_company(db: Session, company: Company, log=print) -> None:
    if company.status == "new":
        enrich.enrich(db, company, log)
        db.commit()
    if company.status != "enriched":
        return
    brief = ai.analyze_company(company)
    company.brief = brief
    company.fit = int(brief.get("fit") or 0)
    company.fit_reason = brief.get("fit_reason")
    if not company.country and brief.get("country"):
        company.country = str(brief["country"]).upper()[:2]
    if brief.get("brand_name") and len(brief["brand_name"]) <= 80:
        brief["legal_name"] = company.name
        company.name = brief["brand_name"]
    ws = brief.get("website_score")
    if isinstance(ws, (int, float)) and ws < 50 and brief.get("website_problems"):
        from .collectors.common import add_signal
        add_signal(db, company, "weak_website", "Слабый сайт: " + "; ".join(brief["website_problems"][:3]),
                   {"score": ws, "problems": brief["website_problems"]},
                   (company.audit or {}).get("home_url"), 0.6 if ws < 30 else 0.45)
    scoring.apply(company)
    if brief.get("disqualify"):
        company.status = "disqualified"
        company.compliance_note = brief.get("disqualify_reason")
        db.commit()
        return
    # Малый бизнес с опубликованным Telegram/WhatsApp ведём через мессенджеры, а не email
    from .messenger import messenger_allowed
    small = company.source in ("osm", "places") or brief.get("size_guess") in ("1-10", "11-50")
    if small and any(s.kind in ("telegram", "whatsapp") for s in company.socials) and company.tier in ("A", "B"):
        ok, note = messenger_allowed(company)
        if ok:
            company.channel, company.compliance_note, company.status = "messenger", note, "queued"
            db.commit()
            return
    contact = pick_contact(db, company)
    channel, note = compliance.decide(company, contact)
    company.channel, company.compliance_note = channel, note
    if channel == "email" and company.tier in ("A", "B"):
        draft_first_email(db, company, contact)
        company.status = "queued"
    elif channel == "email":
        company.status = "manual_review"
        company.compliance_note = note + " Уровень C — письмо не готовим автоматически."
    elif channel in ("linkedin", "form"):
        company.status = "linkedin_task"
        if company.tier in ("A", "B"):
            # Готовый текст для ручной отправки: форма на сайте или сообщение в LinkedIn
            _, cases = ai.load_profile()
            case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
            company.brief = {**brief, "manual_message": ai.write_email(company, None, brief, case, company.tier)}
    else:
        company.status = "manual_review"
    db.commit()


def process_new(db: Session, log=print, limit: int | None = None) -> dict:
    limit = limit or settings.max_companies_per_run
    pool = db.scalars(select(Company).where(Company.status.in_(["new", "enriched"]), Company.is_demo.is_(False))
                      .order_by(Company.created_at).limit(2000)).all()
    pool.sort(key=lambda c: max((scoring.signal_weight(s) for s in c.signals), default=0), reverse=True)
    companies = pool[:limit]
    stats = {"processed": 0, "errors": 0}
    for c in companies:
        try:
            log(f"Обработка {c.domain}…")
            process_company(db, c, log)
            stats["processed"] += 1
        except Exception as exc:
            db.rollback()
            c.error = f"{type(exc).__name__}: {exc}"[:1000]
            db.commit()
            stats["errors"] += 1
            log(f"Ошибка {c.domain}: {exc}")
    log(f"Обработано {stats['processed']}, ошибок {stats['errors']}")
    return stats


def rescore_all(db: Session, log=print) -> int:
    """Сигналы стареют каждый день — пересчитываем качество всех обработанных лидов."""
    rows = db.scalars(select(Company).where(Company.fit.isnot(None), Company.is_demo.is_(False))).all()
    reopened = 0
    for c in rows:
        scoring.apply(c)
        # UK/ЕС, отложенные из-за отсутствия политики, снова в работу, если уведомление теперь есть
        if (c.status == "linkedin_task" and (c.compliance_note or "").endswith("Пока только LinkedIn вручную.")
                and compliance.privacy_ready("email")):
            c.status = "enriched"
            reopened += 1
    if reopened:
        log(f"Возвращено в обработку лидов из UK/ЕС: {reopened}")
    db.commit()
    log(f"Качество пересчитано у {len(rows)} лидов")
    return len(rows)


def assess_tenders(db: Session, log=print, limit: int = 40) -> int:
    rows = db.scalars(select(Tender).where(Tender.fit.is_(None)).order_by(Tender.deadline).limit(limit)).all()
    for t in rows:
        t.ai = ai.analyze_tender(t)
        t.fit = int(t.ai.get("fit") or 0)
        db.commit()
    log(f"Тендеры: оценено {len(rows)}")
    return len(rows)


def resolve_auto() -> str:
    """Один адрес для внешнего расписания (раз в 30 минут): само решает, что запускать."""
    now = utcnow()
    if now.hour == 6 and now.minute < 30:
        return "full"
    if now.hour % 2 == 0 and now.minute < 30:
        return "process"
    return "tick"


def run(kind: str) -> int | None:
    """Запуск задачи с журналом. Одновременно выполняется только одна задача."""
    if kind == "auto":
        kind = resolve_auto()
    if not _lock.acquire(blocking=False):
        return None
    db = SessionLocal()
    entry = RunLog(kind=kind, status="running", log="")
    db.add(entry)
    db.commit()

    def log(line: str) -> None:
        entry.log = (entry.log or "") + f"[{utcnow():%H:%M:%S}] {line}\n"
        db.commit()

    stats = {}
    try:
        if kind in ("collect_appstore", "full"):
            stats["appstore"] = appstore.collect(db, log)
        if kind in ("collect_funding", "full"):
            stats["funding"] = funding.collect(db, log)
        if kind in ("collect_hn", "full"):
            stats["hn"] = hn.collect(db, log)
        if kind in ("collect_yc", "full"):
            stats["yc"] = yc.collect(db, log)
        if kind in ("collect_jobs", "full"):
            stats["jobs"] = jobs.collect(db, log)
        if kind in ("collect_tenders", "full"):
            stats["tenders"] = tenders.collect(db, log)
            stats["tenders_assessed"] = assess_tenders(db, log)
        if kind in ("collect_local", "full"):
            stats["local"] = local_business.collect(db, log)
        if kind in ("rescore", "full"):
            stats["rescore"] = rescore_all(db, log)
        if kind in ("process", "full"):
            stats["process"] = process_new(db, log)
        if kind in ("messenger", "full", "tick"):
            from . import messenger
            stats["messenger"] = messenger.run_cycle(db, log)
        if kind in ("send", "full", "tick"):
            stats["send"] = outreach.send_due(db, log)
        if kind in ("poll", "full", "tick"):
            stats["poll"] = outreach.poll_replies(db, log)
        entry.status = "ok"
    except Exception as exc:
        db.rollback()
        entry.status = "error"
        log(f"Ошибка: {exc}\n{traceback.format_exc()[-1500:]}")
    finally:
        entry.stats, entry.finished_at = stats, utcnow()
        db.commit()
        run_id = entry.id
        db.close()
        _lock.release()
    return run_id


def run_async(kind: str) -> bool:
    if _lock.locked():
        return False
    threading.Thread(target=run, args=(kind,), daemon=True).start()
    return True
