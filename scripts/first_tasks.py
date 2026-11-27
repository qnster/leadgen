"""Первая пачка ручных задач: анализ лидов с сильными сигналами и список топ-лидов с готовыми текстами.

    .\\.venv\\Scripts\\python.exe scripts\\first_tasks.py 60 15

Анализирует до N необработанных лидов (сначала самые сильные сигналы), берёт топ-K горячих и тёплых
и пишет data/first_tasks.md: кому, почему, где найти ЛПР, текст для LinkedIn (до 300 символов) и для email/формы.
Ничего не отправляет.
"""
import json
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app import ai, pipeline, scoring  # noqa: E402
from app.config import BASE_DIR, settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.models import SIGNAL_LABELS, Company, Message  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 60
K = int(sys.argv[2]) if len(sys.argv) > 2 else 15
settings.pagespeed_enabled = bool(settings.pagespeed_key)
if not settings.ai_enabled:
    sys.exit("Нужен ANTHROPIC_API_KEY в .env")

init_db()
db = SessionLocal()
print("Анализ лидов…", flush=True)
pipeline.process_new(db, lambda line: print(" ", line, flush=True), limit=N)

ACTIVE = ["queued", "linkedin_task", "manual_review"]
rows = db.scalars(select(Company).where(Company.status.in_(ACTIVE), Company.tier.in_(["A", "B"]),
                                        Company.is_demo.is_(False), Company.fit.isnot(None))).all()
rows.sort(key=scoring.priority_key)
rows = rows[:K]

LINKEDIN_SYSTEM = (
    "You write a LinkedIn connection request note from a software agency founder. Max 280 characters. "
    "One concrete observation from the facts, one line on what we do, a soft question. No links, no flattery, "
    "no 'congrats on raising'. Answer with JSON only."
)

out = [f"# Первая пачка задач — {len(rows)} лидов\n",
       "Порядок: сначала самые сильные. Для каждого: найдите ЛПР по ссылке LinkedIn → отправьте запрос в друзья "
       "с текстом → если есть email или форма, отправьте письмо. После — отметьте лид в админке «В контакте».\n"]
for i, c in enumerate(rows, 1):
    b = c.brief or {}
    msg = db.scalar(select(Message).where(Message.company_id == c.id, Message.status == "draft"))
    email = {"subject": msg.subject, "body": msg.body} if msg else b.get("manual_message")
    contact = msg.contact.email if msg and msg.contact else None
    owner = b.get("owner_name")
    facts = {"company": b.get("brand_name") or c.name, "summary": b.get("summary"), "hooks": b.get("hooks"),
             "signals": [s.title for s in c.signals][:4], "offer": b.get("recommended_offer"),
             "owner": owner}
    try:
        li = ai._json(ai._call(settings.model_write, LINKEDIN_SYSTEM,
                               f"Facts: {json.dumps(facts, ensure_ascii=False)[:2500]}\n"
                               f"Sender: {settings.sender_name}, {settings.company_name}\n"
                               'Return JSON: {"note": "..."}', max_tokens=3000))["note"]
    except Exception as exc:
        li = f"(не удалось сгенерировать: {exc})"
    who = owner or "founder / CEO / CTO"
    li_search = ("https://www.linkedin.com/search/results/people/?keywords="
                 + quote(f"{owner or ''} {b.get('brand_name') or c.name} {'' if owner else 'founder'}".strip()))
    form = (c.audit or {}).get("contact_form")
    out.append(f"## {i}. {b.get('brand_name') or c.name} — {scoring.QUALITY.get(c.tier)} · {round(c.score or 0)}")
    out.append(f"- Сайт: https://{c.domain} · страна: {c.country or '—'} · карточка: {settings.public_base_url}/leads/{c.id}")
    out.append(f"- Почему: {'; '.join(scoring.explain(c))}")
    out.append(f"- Сигналы: {'; '.join(SIGNAL_LABELS.get(s.type, s.type) + ' — ' + s.title for s in c.signals[:3])}")
    out.append(f"- Что предложить: {b.get('recommended_offer') or '—'}")
    out.append(f"- Кому писать: **{who}** → [найти в LinkedIn]({li_search})")
    if contact:
        out.append(f"- Email: {contact}")
    if form:
        out.append(f"- Форма на сайте: {form}")
    out.append(f"\n**LinkedIn (запрос в друзья, {len(li)} симв.):**\n\n> {li}\n")
    if email:
        out.append(f"**Письмо{' / текст для формы' if form and not contact else ''}:**\n")
        out.append(f"> **{email.get('subject')}**\n>\n> " + (email.get("body") or "").replace("\n", "\n> ") + "\n")
    out.append("---")

total, lines = ai.cost_report()
out.append(f"\n_Расход AI на эту пачку: ≈ ${total:.2f}_")
report = BASE_DIR / "data" / "first_tasks.md"
report.write_text("\n".join(out), encoding="utf-8")
print(f"\nГотово: {report} · ≈ ${total:.2f}")
