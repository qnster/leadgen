"""Пробный прогон AI на реальных лидах из локальной базы — чтобы оценить качество текстов и стоимость.

    .\\.venv\\Scripts\\python.exe scripts\\ai_trial.py 50

Берёт до N реальных компаний (разные источники), заново прогоняет бриф → скоринг → письмо/приветствие,
для мессенджеров имитирует ответ «Hi, I'm the owner, what is it about?» и показывает предложение.
Оценивает 10 тендеров. Отчёт: data/ai_trial.md. Ничего не отправляет.
"""
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app import ai, messenger, pipeline  # noqa: E402
from app.config import BASE_DIR, settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.models import ChatMessage, Company, Conversation, Message, Tender  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 50
settings.pagespeed_enabled = False  # для скорости прогона; на сервере аудит включён
if not settings.ai_enabled:
    sys.exit("AI выключен: впишите ANTHROPIC_API_KEY в .env и уберите строку AI_ENABLED=false")

init_db()
db = SessionLocal()
by_source = defaultdict(list)
for c in db.scalars(select(Company).where(Company.is_demo.is_(False),
                                          Company.status.notin_(["needs_domain", "unreachable"]))
                    .order_by(Company.page_text.is_(None), Company.id)).all():
    by_source[c.source].append(c)
picked = []
while len(picked) < N and any(by_source.values()):  # поровну из каждого источника
    for src in list(by_source):
        if by_source[src] and len(picked) < N:
            picked.append(by_source[src].pop(0))

out = [f"# Пробный прогон AI — {len(picked)} компаний\n"]
for i, c in enumerate(picked, 1):
    for m in c.messages:
        if m.status in ("draft", "approved"):
            m.status = "cancelled"
    for conv in db.scalars(select(Conversation).where(Conversation.company_id == c.id)).all():
        db.delete(conv)
    c.status = "enriched" if c.page_text else "new"
    db.commit()
    print(f"[{i}/{len(picked)}] {c.domain}", flush=True)
    try:
        pipeline.process_company(db, c, lambda *_: None)
    except Exception as exc:
        db.rollback()
        out.append(f"## {c.name} ({c.domain}) — ОШИБКА: {exc}\n")
        continue
    b = c.brief or {}
    out.append(f"## {i}. {c.name} — {c.domain} ({c.source}, {c.country})")
    out.append(f"- Статус: **{c.status}**, уровень {c.tier}, соответствие {c.fit}/100 — {c.fit_reason}")
    if b.get("disqualify"):
        out.append(f"- Отсеяна: {b.get('disqualify_reason')}")
    out.append(f"- О компании: {b.get('summary')}")
    out.append(f"- Боли: {'; '.join(b.get('pains') or [])}")
    out.append(f"- Владелец: {b.get('owner_name')}; предложение: {b.get('recommended_offer')}")
    if b.get("ai_error"):
        out.append(f"- AI-ошибка: {b['ai_error']}")
    msg = db.scalar(select(Message).where(Message.company_id == c.id, Message.status == "draft"))
    if msg:
        out.append(f"\n**Письмо** ({msg.model}, проверка {msg.judge_score}/100: {msg.judge_notes})\n")
        out.append(f"> **{msg.subject}**\n>\n> " + msg.body.replace("\n", "\n> "))
    if c.channel == "messenger":
        messenger.create_conversations(db, lambda *_: None, limit=1)
        conv = db.scalar(select(Conversation).where(Conversation.company_id == c.id))
        if conv:
            out.append(f"\n**{conv.channel} {conv.handle}** — приветствие:\n\n> {conv.messages[0].text}")
            g = conv.messages[0]
            g.status, g.sent_at = "sent", g.created_at
            db.commit()
            messenger.add_inbound(db, conv, "Hi, yes I'm the owner. What is it about?")
            pitch = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conv.id,
                                                        ChatMessage.status == "draft"))
            a = conv.analysis or {}
            out.append(f"\nAI-анализ: {'; '.join(a.get('pains') or [])} → {a.get('solution')}")
            if pitch:
                out.append(f"\n**Предложение после ответа:**\n\n> {pitch.text}")
    out.append("")

out.append("\n# Тендеры (10)\n")
for t in db.scalars(select(Tender).order_by(Tender.deadline).limit(10)).all():
    t.ai = ai.analyze_tender(t)
    t.fit = int(t.ai.get("fit") or 0)
    db.commit()
    out.append(f"- **{'подавать' if t.ai.get('go') else 'не подходит'}** ({t.fit}/100) {t.title} — {t.ai.get('reason')}")

total, lines = ai.cost_report()
out.append("\n# Расход\n")
out += [f"- {line}" for line in lines]
out.append(f"- **Итого ≈ ${total:.2f}** (≈ ${total / max(1, len(picked)):.3f} на компанию)")
report = BASE_DIR / "data" / "ai_trial.md"
report.write_text("\n".join(out), encoding="utf-8")
print(f"\nОтчёт: {report}\nИтого ≈ ${total:.2f}")
