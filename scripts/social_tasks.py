"""Ручные задачи по лидам с соцсетями: сначала Telegram/WhatsApp, потом Instagram/Facebook.

    .\\.venv\\Scripts\\python.exe scripts\\social_tasks.py 15

1) собирает малый бизнес из городов seeds/local_business.json (OpenStreetMap),
2) обходит сайты без AI и ищет соцсети/мессенджеры,
3) AI анализирует только компании с соцсетями,
4) пишет data/social_tasks.md: топ-K с готовым приветствием и ссылкой в личку. Ничего не отправляет.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app import ai, enrich, pipeline, scoring  # noqa: E402
from app.collectors import local_business  # noqa: E402
from app.collectors.common import load_seed  # noqa: E402
from app.config import BASE_DIR, settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.messenger import CHANNEL_LABELS, CHANNEL_PRIORITY, messenger_allowed, social_matches_company  # noqa: E402
from app.models import SIGNAL_LABELS, Company  # noqa: E402

K = int(sys.argv[1]) if len(sys.argv) > 1 else 15
MAX_ENRICH = int(sys.argv[2]) if len(sys.argv) > 2 else 400
ONLY_TOP = "--top" in sys.argv  # только собрать список из уже проанализированных
settings.pagespeed_enabled = bool(settings.pagespeed_key)
if not settings.ai_enabled:
    sys.exit("Нужен ANTHROPIC_API_KEY в .env")
log = lambda line: print(" ", line, flush=True)  # noqa: E731

init_db()
db = SessionLocal()

if not ONLY_TOP:
    print("1/4 Сбор малого бизнеса из OpenStreetMap…", flush=True)
    cfg = load_seed("local_business.json")
    cfg["cities"] = [c for c in cfg["cities"] if c["name"] != "Austin"]  # Остин уже собран
    local_business._osm(db, cfg, log)

print("2/4 Обход сайтов (без AI)…", flush=True)
new = [] if ONLY_TOP else db.scalars(select(Company).where(Company.source.in_(["osm", "places"]), Company.status == "new",
                                       Company.is_demo.is_(False))).all()[:MAX_ENRICH]
for i, c in enumerate(new, 1):
    try:
        enrich.enrich(db, c, log)
        db.commit()
    except Exception as exc:
        db.rollback()
        log(f"{c.domain}: {exc}")
    if i % 25 == 0:
        print(f"  обошли {i}/{len(new)}", flush=True)


def channels(c: Company) -> list:
    return sorted([s for s in c.socials if s.kind in CHANNEL_PRIORITY and social_matches_company(s, c)],
                  key=lambda s: CHANNEL_PRIORITY.index(s.kind))


print("3/4 AI-анализ компаний с соцсетями…", flush=True)
cands = [c for c in db.scalars(select(Company).where(Company.is_demo.is_(False),
                                                     Company.status.notin_(["unreachable", "disqualified",
                                                                            "needs_domain"]))).all()
         if channels(c) and messenger_allowed(c)[0]]
todo = [] if ONLY_TOP else [c for c in cands if c.fit is None]
print(f"  с соцсетями: {len(cands)}, ещё не анализированы: {len(todo)}", flush=True)
for c in todo:
    try:
        if c.status not in ("new", "enriched"):
            c.status = "enriched"
        pipeline.process_company(db, c, log)
    except Exception as exc:
        db.rollback()
        log(f"{c.domain}: {exc}")

print("4/4 Топ и тексты…", flush=True)
cands = [c for c in cands if channels(c) and c.fit is not None and not (c.brief or {}).get("disqualify")
         and c.status not in ("disqualified", "unsubscribed", "lost")]
cands.sort(key=lambda c: (CHANNEL_PRIORITY.index(channels(c)[0].kind), *scoring.priority_key(c)))
good = [c for c in cands if c.tier in ("A", "B")]
top = (good + [c for c in cands if c.tier == "C" and (c.fit or 0) >= 50])[:K]

out = [f"# Задачи в мессенджерах и соцсетях — {len(top)} лидов\n",
       "Сначала Telegram/WhatsApp, потом Instagram/Facebook; внутри — по качеству. Отправляйте с рабочих "
       "аккаунтов, не больше 5–10 новых чатов в день на канал. Ответ лида вставьте в админку — AI подготовит "
       "предложение.\n"]
for i, c in enumerate(top, 1):
    b = c.brief or {}
    chs = channels(c)
    ch = chs[0]
    greet = ai.write_greeting(c, b.get("owner_name"))
    link = {"whatsapp": lambda h: f"https://wa.me/{h.lstrip('+')}", "telegram": lambda h: f"https://t.me/{h.lstrip('@')}",
            "instagram": lambda h: f"https://ig.me/m/{h}", "facebook": lambda h: f"https://m.me/{h}"}[ch.kind](ch.handle)
    others = ", ".join(f"{CHANNEL_LABELS[s.kind]} {s.handle}" for s in chs[1:])
    out.append(f"## {i}. {b.get('brand_name') or c.name} — {CHANNEL_LABELS[ch.kind]} · "
               f"{scoring.QUALITY.get(c.tier)} · {round(c.score or 0)}")
    out.append(f"- Сайт: https://{c.domain} · {c.country} · {(c.audit or {}).get('local', {}).get('category') or ''}")
    out.append(f"- Написать: **{CHANNEL_LABELS[ch.kind]} {ch.handle}** → {link}" + (f" (ещё: {others})" if others else ""))
    out.append(f"- Владелец: {b.get('owner_name') or 'не указан на сайте'}")
    out.append(f"- Почему: {'; '.join(scoring.explain(c))}")
    probs = b.get("website_problems") or [s.title for s in c.signals][:3]
    out.append(f"- Что не так с сайтом: {'; '.join(probs) if probs else '—'}")
    out.append(f"- Что предложить: {b.get('recommended_offer') or '—'}")
    out.append(f"\n**Первое сообщение:**\n\n> {greet}\n\n---")

total, _ = ai.cost_report()
out.append(f"\n_Расход AI: ≈ ${total:.2f}_")
(BASE_DIR / "data" / "social_tasks.md").write_text("\n".join(out), encoding="utf-8")
print(f"Готово: {len(top)} задач · ≈ ${total:.2f}")
