"""Демо-данные, чтобы посмотреть дашборд до реальных рассылок.

    python scripts/demo_data.py          # добавить
    python scripts/demo_data.py --clear  # удалить только демо-данные
"""
import random
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import delete, select  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.models import Company, Contact, Event, Message, Reply, Signal  # noqa: E402
from app.utils import utcnow  # noqa: E402

SIGNALS = [("hiring_devs", "6 вакансий разработчиков, 2 открыты 30+ дней", 0.12),
           ("app_low_rating", "Приложение: рейтинг 2.9 (412 оценок)", 0.10),
           ("app_stale", "Приложение не обновлялось 540 дн.", 0.05),
           ("slow_site", "Скорость мобильной версии 31/100", 0.04),
           ("accessibility", "Доступность 64/100 (риск EAA/ADA)", 0.06),
           ("nocode_platform", "Продукт сделан на bubble", 0.11)]
COUNTRIES = ["US"] * 5 + ["GB"] * 3 + ["CA", "AU", "DE", "FR", "NL"]
WORDS = ["nova", "peak", "bright", "loop", "harbor", "pixel", "fresh", "urban", "atlas", "swift", "maple", "coral"]
REPLIES = {"interested": "Sure, send it over.", "question": "What would this cost roughly?",
           "not_now": "Not now, maybe next quarter.", "unsubscribe": "Please remove me.",
           "ooo": "I'm out of office until Monday.", "referral": "Please reach out to our CTO instead."}


def clear(db):
    ids = [i for (i,) in db.execute(select(Company.id).where(Company.is_demo.is_(True))).all()]
    if ids:
        for model in (Reply, Message, Contact, Signal, Event):
            db.execute(delete(model).where(model.company_id.in_(ids)))
        db.execute(delete(Company).where(Company.id.in_(ids)))
    db.commit()
    print(f"Удалено демо-компаний: {len(ids)}")


def add(db, n=160):
    rnd = random.Random(42)
    now = utcnow()
    for i in range(n):
        name = f"{rnd.choice(WORDS).title()}{rnd.choice(WORDS).title()}"
        cc = rnd.choice(COUNTRIES)
        tld = {"GB": "co.uk", "CA": "ca", "AU": "com.au", "DE": "de", "FR": "fr", "NL": "nl"}.get(cc, "com")
        created = now - timedelta(days=rnd.randint(0, 45), hours=rnd.randint(0, 23))
        stype, stitle, p_pos = rnd.choice(SIGNALS)
        c = Company(domain=f"{name.lower()}{i}.{tld}", name=name, country=cc, source="demo", is_demo=True,
                    created_at=created, fit=rnd.randint(35, 95), primary_signal=stype,
                    brief={"summary": "Демо-компания", "hooks": [{"fact": stitle, "source": ""}]})
        c.score = round(c.fit * rnd.uniform(0.5, 1.0), 1)
        c.tier = "A" if c.score >= 60 and rnd.random() < .6 else "B" if c.score >= 35 else "C"
        db.add(c)
        db.flush()
        db.add(Signal(company_id=c.id, type=stype, title=stitle, strength=rnd.uniform(.4, .9),
                      detected_at=created, created_at=created))
        if rnd.random() < .3:
            t2 = rnd.choice(SIGNALS)
            if t2[0] != stype:
                db.add(Signal(company_id=c.id, type=t2[0], title=t2[1], strength=.4, detected_at=created))
        if rnd.random() < .15:
            c.status, c.fit_reason = "disqualified", "Демо: не подходит"
            continue
        if cc == "DE":
            c.status, c.channel = "linkedin_task", "linkedin"
            continue
        ct = Contact(company_id=c.id, email=f"founder@{c.domain}", source_url=f"https://{c.domain}/about",
                     mx_ok=True)
        db.add(ct)
        db.flush()
        c.channel = "email"
        sent_at = created + timedelta(days=rnd.randint(0, 3), hours=rnd.randint(1, 8))
        if sent_at > now or rnd.random() < .12:
            c.status = "queued"
            db.add(Message(company_id=c.id, contact_id=ct.id, step=1, subject="quick note", body="Демо-письмо",
                           status="draft", judge_score=rnd.randint(60, 95), model="demo", signal_type=stype,
                           is_demo=True, due_at=now))
            continue
        bounced = rnd.random() < .015
        db.add(Message(company_id=c.id, contact_id=ct.id, step=1, subject="quick note", body="Демо-письмо",
                       status="bounced" if bounced else "sent", sent_at=sent_at, mailbox="anna@demo-mail.com",
                       signal_type=stype, is_demo=True, model="demo", judge_score=85))
        c.status = "contacted"
        if bounced:
            continue
        if sent_at + timedelta(days=3) < now:
            db.add(Message(company_id=c.id, contact_id=ct.id, step=2, subject="Re: quick note", body="bump",
                           status="sent", sent_at=sent_at + timedelta(days=3), mailbox="anna@demo-mail.com",
                           signal_type=stype, is_demo=True, model="template"))
        if rnd.random() < p_pos + .06:
            cat = rnd.choices(list(REPLIES), weights=[p_pos * 10, 2, 3, 2, 2, 1])[0]
            when = min(now, sent_at + timedelta(days=rnd.randint(0, 5), hours=rnd.randint(1, 10)))
            db.add(Reply(company_id=c.id, from_email=ct.email, body=REPLIES[cat], category=cat,
                         summary=f"Демо: {cat}", received_at=when, is_demo=True))
            c.status = {"interested": "replied", "question": "replied", "referral": "replied",
                        "not_now": "nurture", "unsubscribe": "unsubscribed"}.get(cat, c.status)
            if cat in ("interested", "question") and rnd.random() < .55:
                c.status = "meeting"
                db.add(Event(company_id=c.id, kind="meeting", is_demo=True, created_at=when + timedelta(days=2)))
                if rnd.random() < .3:
                    c.status = "won"
                    db.add(Event(company_id=c.id, kind="won", is_demo=True, created_at=when + timedelta(days=9)))
        if rnd.random() < .12:
            db.add(Event(company_id=c.id, kind="audit_view", is_demo=True,
                         created_at=sent_at + timedelta(hours=rnd.randint(1, 48))))
    db.commit()
    print(f"Добавлено демо-компаний: {n}")


if __name__ == "__main__":
    init_db()
    with SessionLocal() as session:
        clear(session) if "--clear" in sys.argv else add(session)
