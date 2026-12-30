"""Конвейер: сбор сигналов -> обогащение -> AI-бриф -> скоринг -> комплаенс -> черновик письма."""
import os
import threading
import traceback

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from datetime import timedelta

from . import ai, compliance, enrich, experiments, learning, niches, outreach, scoring
from .collectors import appstore, funding, hn, jobs, local_business, news, remote_jobs, tenders
from .collectors.common import is_suppressed
from .config import settings
from .db import SessionLocal
from .models import Company, Contact, Event, Message, Reply, RunLog, Tender
from .utils import memory_mb, utcnow

_lock = threading.Lock()

RUN_KINDS = {
    "district_free": "Finike, Kumluca, Demre, Kemer: открытая карта и сайты компаний (бесплатно)",
    "maps_reread": "Районы: дополнить лидов из уже оплаченных данных Google Карт (бесплатно)",
    "maps_complaints": "Apify 2 · жалобы у крупных компаний районов · остаток, до $0.35",
    "maps_more": "Apify 2 · виллы, трансфер, склады, упаковка, медцентры, бухгалтеры · остаток",
    "maps_rest": "Apify 2 · все остальные отрасли · весь остаток месяца",
    "maps_hotels": "Apify 2 · отели и спа · до $0.55",
    "maps_service": "Apify 2 · услуги и туризм · до $1.10",
    "maps_trade": "Apify 2 · торговля и производство · до $1.10",
    "maps_coast": "Apify 2 · побережье · до $0.85",
    "district_reviews": "Apify · отзывы и реклама только Finike и Kumluca (до 10 лидов, расходует лимит)",
    "collect_demre": "Demre · все отрасли",
    "collect_kemer": "Kemer · все отрасли",
    "collect_finike": "Finike · все отрасли",
    "collect_kumluca": "Kumluca · все отрасли",
    "collect_appstore": "Сигналы: App Store",
    "collect_jobs": "Сигналы: вакансии",
    "collect_remote": "Сигналы: удалённые вакансии (RemoteOK, Remotive, We Work Remotely)",
    "collect_funding": "Сигналы: инвестраунды (SEC)",
    "collect_news": "Сигналы: инвестраунды в Европе, UK, Канаде, Австралии (новости)",
    "collect_tenders": "Тендеры",
    "collect_hn": "Сигналы: Hacker News (вакансии, запросы на подрядчика)",
    "rescore": "Пересчитать качество лидов",
    "collect_local": "Малый бизнес (карты)",
    "apify": "Отзывы и реклама через Apify (платно, 40 лидов за запуск)",
    "apify_li": "Активность ЛПР в LinkedIn через Apify (платно, 25 ЛПР за запуск)",
    "apify_notes": "Жалобы из последних проверок Apify в заметки лидов (бесплатно)",
    "night_voice": "Голосовые записи в текст и перевод (ночью по Турции, бесплатно)",
    "check_leads": "Проверки лидов: реклама, соцсети, новости, санкции (без токенов)",
    "collect_tr": "Турция: логистические компании (карты, UTİKAD, вакансии, новости)",
    "check_phones": "Турция: проверить телефоны лидов (бесплатно, без AI)",
    "messenger": "Мессенджеры: диалоги, отправка, ответы",
    "tick": "Текущая работа: мессенджеры, отправка, ответы",
    "cycle": "Обработка новых лидов + мессенджеры, отправка, ответы",
    "auto": "Авто (по расписанию)",
    "process": "Обработка новых компаний",
    "send": "Отправка писем",
    "poll": "Проверка входящих",
    "full": "Полный цикл",
    "rewrite": "Переписать неотправленные тексты (новый отправитель или стиль)",
    "people": "Найти ЛПР (руководители из SEC, имена с сайтов)",
    "find_dm": "Найти соцсети и мессенджеры ЛПРов на сайтах компаний",
}


def pick_contact(db: Session, company: Company) -> Contact | None:
    usable = [c for c in company.contacts if c.mx_ok is not False and not is_suppressed(db, c.email)]
    usable.sort(key=lambda c: (c.is_generic, c.id or 0))  # сначала личные адреса
    return usable[0] if usable else None


def auto_ok(company: Company, ok: bool, verdict: dict) -> bool:
    """Письмо уходит без человека, только если включено AUTO_APPROVE, проверка ≥ AUTO_APPROVE_MIN
    (по умолчанию 85) и лид категории A или B. Остальные ждут в «Проверке»."""
    return (settings.auto_approve and ok and int(verdict.get("score", 0)) >= settings.auto_approve_min
            and (company.tier or "C") in settings.auto_approve_tiers)


def draft_first_email(db: Session, company: Company, contact: Contact) -> Message:
    brief = company.brief or {}
    _, cases = ai.load_profile()
    case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
    angle = experiments.choose(db, company)
    email = ai.write_email(company, contact, brief, case, company.tier or "B", angle=angle)
    verdict = ai.judge(email, brief, case)
    ok = bool(verdict.get("pass")) and int(verdict.get("score", 0)) >= settings.judge_threshold
    if not ok and settings.ai_enabled:  # одна попытка исправить письмо по замечаниям проверяющего
        retry = ai.write_email(company, contact, brief, case, company.tier or "B", feedback=verdict.get("issues"),
                               angle=angle)
        verdict2 = ai.judge(retry, brief, case)
        if int(verdict2.get("score", 0)) > int(verdict.get("score", 0)):
            email, verdict = retry, verdict2
            ok = bool(verdict.get("pass")) and int(verdict.get("score", 0)) >= settings.judge_threshold
    msg = Message(company_id=company.id, contact_id=contact.id, step=1, kind="first", variant=angle,
                  subject=(email.get("subject") or "")[:300], body=email.get("body", ""),
                  model=email.get("model"), judge_score=int(verdict.get("score", 0)),
                  judge_notes="; ".join(verdict.get("issues", [])),
                  status="approved" if auto_ok(company, ok, verdict) else "draft",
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
    if brief.get("niche") and niches.get(brief["niche"]):
        company.niche = brief["niche"]
    if not brief.get("owner_name"):  # ЛПР из YC / SEC, если на сайте имени нет
        from .people import best as best_person
        top = best_person(company)
        if top:
            brief["owner_name"], brief["owner_title"] = top["name"], top.get("title")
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
        # второй канал — LinkedIn; заметка нужна сразу, чтобы задача на дашборде была готова к работе
        company.brief = with_channel_messages(company, company.brief or {})
    elif channel == "email":
        company.status = "manual_review"
        company.compliance_note = note + " Уровень C — письмо не готовим автоматически."
    elif channel in ("linkedin", "form"):
        company.status = "linkedin_task"
        if company.tier in ("A", "B"):
            # Готовый текст для ручной отправки: форма на сайте или сообщение в LinkedIn
            _, cases = ai.load_profile()
            case = next((c for c in cases if c["id"] == brief.get("best_case_id")), None)
            company.brief = with_channel_messages(
                company, {**brief, "manual_message": ai.write_email(company, None, brief, case, company.tier)})
    else:
        company.status = "manual_review"
    db.commit()


SOURCE_PRIOR = {"manual": 1.3, "inbound": 1.5, "hn": 1.15, "jobs": 1.1, "remote_jobs": 1.05, "appstore": 1.1, "news": 1.1, "sec_form_d": 1.0, "yc": 0.95,
                "osm": 0.9, "places": 0.9}


def pre_priority(c: Company) -> float:
    """Порядок AI-анализа до самого анализа: сила сигналов × ниша × источник."""
    sig = max((scoring.signal_weight(s) for s in c.signals), default=0)
    niche = niches.base_weight(c.niche or niches.guess(c))
    return (0.4 + sig) * niche * SOURCE_PRIOR.get(c.source or "", 1.0)


def with_channel_messages(company: Company, brief: dict, only: list[str] | None = None,
                          prefetched: dict | None = None) -> dict:
    """Короткие крючки под каждый канал лида (WhatsApp, Telegram, Facebook, Instagram, LinkedIn, email)."""
    from . import channels
    from . import shots
    from .db import SessionLocal
    kinds = [ch["kind"] for ch in channels.available(company) if ch["kind"] != "form"]
    if only:
        kinds = [k for k in kinds if k in only]
    image = label = None
    try:
        if not channels.has_dm(channels.available(company)) and prefetched is None:
            raise LookupError  # без контакта ЛПРа лида нет в задачах — скриншот не нужен
        sdb = SessionLocal()
        try:
            s = shots.ensure(sdb, company, prefetched)
            image, label = shots.image_block(s), (s.label if s else None)
            sdb.commit()
        finally:
            sdb.close()
    except Exception:
        pass
    msgs = ai.channel_messages(company, brief, kinds, image=image, shot_label=label)
    if only and "ai_error" not in msgs:
        msgs = {**(brief.get("msgs") or {}), **msgs}
    if "ai_error" in msgs and len(msgs) == 1:
        return brief
    out = {**brief, "msgs": msgs}
    if msgs.get("linkedin"):
        out["linkedin_note"] = msgs["linkedin"]
    return out


def process_new(db: Session, log=print, limit: int | None = None) -> dict:
    import gc
    from sqlalchemy.orm import defer, selectinload
    limit = limit or settings.max_companies_per_run
    pool = db.scalars(select(Company).where(Company.status.in_(["new", "enriched"]), Company.is_demo.is_(False),
                                            Company.campaign.is_(None))
                      .options(defer(Company.page_text), selectinload(Company.signals))
                      .order_by(Company.created_at).limit(2000)).all()
    pool.sort(key=pre_priority, reverse=True)
    ids = [c.id for c in pool[:limit]]
    del pool
    gc.collect()
    companies = [c for c in (db.get(Company, i) for i in ids) if c]
    stats = {"processed": 0, "errors": 0}
    for n, c in enumerate(companies, 1):
        if n % 10 == 0:
            gc.collect()
            mem = memory_mb()
            if mem:
                log(f"Память: {mem}")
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


STARTUP_SOURCES = ("yc", "hn", "sec_form_d", "appstore", "jobs", "news", "remote_jobs", "manual")


def stack_signals(db: Session, log=print, limit: int = 15) -> int:
    """Перекрёстная проверка перспективных стартапов в других источниках: вакансии на их job-борде и их
    приложение в App Store. Независимые сигналы подтверждают друг друга и поднимают лид в «горячие»."""
    from .collectors import appstore as appstore_mod, jobs as jobs_mod
    from .collectors.common import http_client
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False), Company.fit >= 45,
                                            Company.source.in_(STARTUP_SOURCES),
                                            Company.status.notin_(["disqualified", "unsubscribed", "archived", "ignored", "lost", "won"]))
                      .order_by(Company.score.desc().nullslast()).limit(300)).all()
    todo = [c for c in rows if "stack_checked" not in (c.audit or {})][:limit]
    added = 0
    with http_client(timeout=10) as client:
        for c in todo:
            before = len(c.signals)
            ats = (c.audit or {}).get("ats")
            if ats:
                jobs_mod.scan_board(db, client, {"name": c.name, **ats}, log, company=c)
            appstore_mod.check_company_apps(db, client, c)
            audit = dict(c.audit or {})
            audit["stack_checked"] = utcnow().isoformat(timespec="seconds")
            c.audit = audit
            scoring.apply(c)
            added += len(c.signals) - before
            db.commit()
    log(f"Перекрёстная проверка: компаний {len(todo)}, новых сигналов {added}")
    return added


def _last_sent(c: Company):
    return max((m.sent_at for m in c.messages if m.sent_at), default=None)


def reengage(db: Session, log=print) -> int:
    """Повторный заход: лид молчал или просил «не сейчас», а теперь появился новый сигнал."""
    cutoff = utcnow() - timedelta(days=settings.reengage_days)
    rows = db.scalars(select(Company).where(Company.status.in_(["contacted", "awaiting", "nurture"]),
                                            Company.is_demo.is_(False))).all()
    n = 0
    for c in rows:
        last = _last_sent(c)
        if not last or last > cutoff or any(r.category not in ("ooo", "bounce") and r.category != "not_now"
                                            for r in c.replies):
            continue
        if any(m.status in ("draft", "approved") for m in c.messages):
            continue
        fresh = [s for s in c.signals if (s.detected_at or s.created_at) and (s.detected_at or s.created_at) > last]
        if not fresh:
            continue
        audit = dict(c.audit or {})
        audit["reengage"] = utcnow().isoformat(timespec="seconds")
        c.audit, c.status = audit, "enriched"
        n += 1
    db.commit()
    if n:
        log(f"Повторный заход по новым сигналам: {n} лидов")
    return n


def escalate(db: Session, log=print, limit: int = 20) -> int:
    """Второе касание в LinkedIn параллельно письмам: через ESCALATE_DAYS после первого письма без ответа
    (A и B). Письма-продолжения при этом идут своим чередом. LinkedIn — не больше ~20–25 запросов в неделю."""
    cutoff = utcnow() - timedelta(days=settings.escalate_days)
    rows = db.scalars(select(Company).where(Company.status.in_(["contacted", "awaiting"]), Company.tier.in_(["A", "B"]),
                                            Company.is_demo.is_(False))).all()
    n = 0
    for c in rows:
        if n >= limit or (c.audit or {}).get("escalated") or c.replies:
            continue
        first = min((m.sent_at for m in c.messages if m.sent_at), default=None)
        if not first or first > cutoff:
            continue
        brief = dict(c.brief or {})
        brief["linkedin_note"] = ai.linkedin_note(c, brief)
        audit = dict(c.audit or {})
        audit["escalated"] = utcnow().isoformat(timespec="seconds")
        c.brief, c.audit, c.status = brief, audit, "linkedin_task"
        c.compliance_note = ("Письмо без ответа — второе касание в LinkedIn (заметка готова на карточке). "
                             "Письма-продолжения уходят по расписанию.")
        n += 1
    db.commit()
    if n:
        log(f"Второе касание в LinkedIn: {n} лидов")
    return n


def fill_missing_texts(db: Session, log=print, limit: int = 10) -> int:
    """Лид в ручных задачах (есть прямой контакт ЛПРа), но текстов нет — например, «Ручная проверка» без страны
    или ЛПР нашёлся позже обработки. Пишем короткие сообщения, чтобы задача на дашборде была готова."""
    from . import channels
    from .metrics import TASK_STATUSES
    statuses = [st for st in TASK_STATUSES if st not in ("awaiting", "replied")]
    rows = db.scalars(select(Company).where(Company.status.in_(statuses), Company.tier.in_(["A", "B"]),
                                            Company.is_demo.is_(False), Company.brief.isnot(None), Company.campaign.is_(None))
                      .order_by(Company.score.desc().nullslast()).limit(300)).all()
    todo = [c for c in rows if not (c.brief or {}).get("msgs") and channels.has_dm(channels.available(c))][:limit]
    n = 0
    for c in todo:
        try:
            c.brief = with_channel_messages(c, dict(c.brief or {}))
            db.commit()
            n += 1 if (c.brief or {}).get("msgs") else 0
        except Exception as exc:
            db.rollback()
            log(f"{c.domain}: тексты не написаны ({str(exc)[:120]})")
    if todo:
        log(f"Тексты для задач: написано {n} из {len(todo)}")
    return n


def rewrite_texts(db: Session, log=print, limit: int = 80) -> int:
    """Пишет заново неотправленные тексты: заметки LinkedIn, тексты для форм, черновики первых писем
    и приветствия в мессенджерах — от текущего отправителя и в текущем стиле."""
    from .metrics import TASK_STATUSES
    from .models import ChatMessage, Conversation
    rows = db.scalars(select(Company).where(Company.status.in_(TASK_STATUSES), Company.tier.in_(["A", "B"]),
                                            Company.is_demo.is_(False)).order_by(Company.score.desc())
                      .limit(limit)).all()
    _, cases = ai.load_profile()
    from . import channels, shots
    rows = [c for c in rows if channels.has_dm(channels.available(c))]
    pre = shots.prefetch(shots.missing(db, rows))
    log(f"Скриншоты: снято {sum(1 for v in pre.values() if v and not v.get('error'))} из {len(pre)}")
    n = 0
    for c in rows:
        try:
            brief = with_channel_messages(c, dict(c.brief or {}), prefetched=pre.get(c.id))
            if brief.get("manual_message"):
                case = next((x for x in cases if x["id"] == brief.get("best_case_id")), None)
                brief["manual_message"] = ai.write_email(c, None, brief, case, c.tier,
                                                         angle=experiments.choose(db, c))
            c.brief = brief
            for m in list(c.messages):
                if m.status == "draft" and m.kind in (None, "first") and m.contact:
                    m.status = "cancelled"
                    draft_first_email(db, c, m.contact)
            db.commit()
            n += 1
        except Exception as exc:
            db.rollback()
            log(f"{c.domain}: {exc}")
    greetings = db.scalars(select(ChatMessage).join(Conversation).where(
        ChatMessage.kind == "greeting", ChatMessage.status.in_(["draft", "approved"]))).all()
    for g in greetings:
        g.text = ai.write_greeting(g.conversation.company, g.conversation.owner_name)
    db.commit()
    log(f"Переписано: лидов {n}, приветствий {len(greetings)}")
    return n


def daily_digest(db: Session, log=print) -> None:
    from . import notify
    since = utcnow() - timedelta(days=1)
    hot = db.query(Company).filter(Company.tier == "A", Company.status.in_(["queued", "linkedin_task", "replied"]),
                                   Company.is_demo.is_(False)).count()
    drafts = db.query(Message).filter(Message.status == "draft").count()
    replies = db.query(Reply).filter(Reply.received_at >= since, Reply.category.notin_(["bounce", "ooo"])).count()
    views = db.query(Event).filter(Event.kind.in_(["audit_view", "prototype_view"]), Event.created_at >= since).count()
    tasks = db.query(Company).filter(Company.status == "linkedin_task").count()
    text = (f"Лидогенератор, сводка за сутки:\n• ответов: {replies}\n• просмотров аудита/прототипа: {views}\n"
            f"• сильных лидов в работе: {hot}\n• писем ждут проверки: {drafts}\n• ручных задач: {tasks}")
    channel = notify.send(db, text + f"\n{settings.public_base_url}")
    log(f"Сводка отправлена: {channel}")


YC_RETIRED_NOTE = "Источник YC отключён: правила YC запрещают коммерческое использование данных каталога."
OPEN_STATUSES = ("new", "enriched", "needs_domain", "queued", "linkedin_task", "manual_review")


def retire_yc(db: Session, log=print) -> int:
    """Лиды, пришедшие только из каталога YC и без контакта с нами, выводим из работы (статус «Не подходит»).
    Лиды с другими сигналами (вакансии, раунды, приложение) остаются — их нашли в других источниках."""
    rows = db.scalars(select(Company).where(Company.source == "yc", Company.status.in_(OPEN_STATUSES),
                                            Company.is_demo.is_(False))).all()
    n = 0
    for c in rows:
        if any(s.type != "yc_startup" for s in c.signals):
            continue
        c.status, c.compliance_note = "disqualified", YC_RETIRED_NOTE
        for m in c.messages:
            if m.status in ("draft", "approved"):
                m.status = "cancelled"
        n += 1
    db.commit()
    if n:
        log(f"Источник YC отключён: из работы выведено {n} лидов, у которых нет других сигналов")
    return n


def rescore_all(db: Session, log=print) -> int:
    """Сигналы стареют каждый день — пересчитываем качество всех обработанных лидов."""
    retire_yc(db, log)
    learning.refresh(db, log)
    reengage(db, log)
    escalate(db, log)
    rows = db.scalars(select(Company).where(Company.is_demo.is_(False))).all()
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
    """Один адрес для внешнего расписания. GitHub запускает его нерегулярно (2–3 раза в сутки вместо каждых
    30 минут), поэтому решаем не по часам, а по тому, что давно не выполнялось: полный сбор — раз в сутки,
    обработка новых лидов вместе с отправкой и ответами — раз в 2 часа, в остальное время — отправка и ответы."""
    now = utcnow()
    with SessionLocal() as db:
        def since(*kinds):
            t = db.scalar(select(func.max(RunLog.started_at)).where(RunLog.kind.in_(kinds)))
            return now - t if t else None
        full = since("full")
        if full is None or full > timedelta(hours=20):
            return "full"
        proc = since("process", "cycle", "full")
        if proc is None or proc > timedelta(hours=2):
            return "cycle"
    return "tick"


def _keep_awake(stop: threading.Event) -> None:
    """Бесплатный Render усыпляет сервис через 15 минут без входящих запросов и обрывает долгую задачу.
    Пока задача идёт, раз в 5 минут обращаемся к себе по внешнему адресу (Render задаёт RENDER_EXTERNAL_URL)."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    import httpx
    while not stop.wait(300):
        try:
            httpx.get(url.rstrip("/") + "/healthz", timeout=30)
        except Exception:
            pass


def run(kind: str) -> int | None:
    """Запуск задачи с журналом. Одновременно выполняется только одна задача."""
    if kind == "auto":
        kind = resolve_auto()
    if not _lock.acquire(blocking=False):
        return None
    awake = threading.Event()
    threading.Thread(target=_keep_awake, args=(awake,), daemon=True).start()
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
        if kind in ("collect_news", "full"):
            stats["news"] = news.collect(db, log)
        if kind in ("collect_hn", "full"):
            stats["hn"] = hn.collect(db, log)
        if kind in ("collect_jobs", "full"):
            stats["jobs"] = jobs.collect(db, log)
        if kind in ("collect_remote", "full"):
            stats["remote_jobs"] = remote_jobs.collect(db, log)
        if kind in ("collect_tenders", "full"):
            stats["tenders"] = tenders.collect(db, log)
            stats["tenders_assessed"] = assess_tenders(db, log)
        if kind in ("collect_local", "full"):
            stats["local"] = local_business.collect(db, log)
        if kind in ("collect_finike", "collect_kumluca", "collect_demre", "collect_kemer"):
            from . import regional
            stats["regional"] = regional.collect(db, kind.split("_")[1].title(), log)
        if kind == "collect_tr":
            from .collectors import tr_logistics
            stats["tr"] = tr_logistics.collect(db, log)
        if kind == "night_voice":
            from . import speech
            stats["voice"] = speech.night(db, log)
        if kind == "check_leads":
            from . import checks
            stats["checks"] = checks.run(db, log)
        if kind in ("maps_reread", "maps_complaints"):
            from . import district_places
            stats[kind] = (district_places.reread if kind == "maps_reread" else district_places.complaints)(db, log)
        if kind == "district_free":
            from . import district_places
            stats["osm"] = district_places.osm(db, log)
            stats["sites"] = district_places.sites(db, log)
        if kind in ("maps_hotels","maps_service","maps_trade","maps_coast","maps_rest","maps_more"):
            from . import district_places
            stats[kind] = district_places.collect(db,kind,log)
        if kind == "district_reviews":
            from . import paid
            stats["district_reviews"] = paid.run(db, log, limit=10, districts=True)
        if kind == "apify":
            from . import paid
            stats["apify"] = paid.run(db, log)
        if kind == "apify_li":
            from . import paid
            stats["apify_li"] = paid.run_linkedin(db, log)
        if kind == "apify_notes":
            from . import paid
            stats["apify_notes"] = paid.refill(db, log)
        if kind == "check_phones":
            from .collectors import tr_maps
            stats["phones"] = tr_maps.verify(db, db.scalars(select(Company).where(
                Company.campaign.is_not(None), Company.status == "linkedin_task")).all(), log)
        if kind == "full" and memory_mb():
            log(f"Память после сбора: {memory_mb()}")
        if kind in ("rescore", "full"):
            stats["rescore"] = rescore_all(db, log)
        if kind in ("process", "full", "people", "cycle"):
            from .people import enrich_people
            stats["people"] = enrich_people(db, log, limit=40 if kind != "people" else 300)
        if kind in ("process", "full", "cycle"):
            learning.load(db)
            stats["process"] = process_new(db, log)
            stats["stack"] = stack_signals(db, log)
        # после обработки: у свежих тёплых лидов сразу ищем личные соцсети ЛПРа на их сайтах
        if kind in ("full", "people", "find_dm", "cycle"):
            from . import dm_finder
            stats["find_dm"] = dm_finder.find(db, log, limit=80 if kind == "find_dm" else 40)
            stats["texts"] = fill_missing_texts(db, log)
        if kind in ("messenger", "full", "tick", "cycle"):
            from . import messenger
            stats["messenger"] = messenger.run_cycle(db, log)
        if kind in ("send", "full", "tick", "cycle"):
            stats["send"] = outreach.send_due(db, log)
        if kind in ("poll", "full", "tick", "cycle"):
            stats["poll"] = outreach.poll_replies(db, log)
        if kind == "rewrite":
            stats["rewrite"] = rewrite_texts(db, log)
        if kind == "full":
            daily_digest(db, log)
        entry.status = "ok"
        if memory_mb():
            log(f"Память в конце: {memory_mb()}")
    except Exception as exc:
        db.rollback()
        entry.status = "error"
        log(f"Ошибка: {exc}\n{traceback.format_exc()[-1500:]}")
    finally:
        awake.set()
        entry.stats, entry.finished_at = stats, utcnow()
        db.commit()
        run_id = entry.id
        db.close()
        _lock.release()
    return run_id


def is_paused() -> bool:
    """Пауза автозапусков (чтобы не тратить токены AI). Пока не включили на странице «Запуски» — пауза."""
    from .models import KV
    with SessionLocal() as db:
        kv = db.get(KV, "auto_paused")
        return bool(kv.value) if kv else True


def set_paused(value: bool) -> None:
    from .models import KV
    with SessionLocal() as db:
        db.merge(KV(key="auto_paused", value=value))
        db.commit()


def run_scheduled(kind: str) -> int | None:
    return None if is_paused() else run(kind)


def run_async(kind: str) -> bool:
    if _lock.locked():
        return False
    threading.Thread(target=run, args=(kind,), daemon=True).start()
    return True
