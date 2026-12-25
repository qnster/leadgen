"""Вернуть копию в новую пустую базу.

    set DATABASE_URL=строка новой базы
    python scripts/restore_backup.py "C:/Users/…/Documents/Leadgen backups/leadgen-2026-12-25.json.gz"

Голосовые записи берутся из файлов voice-*.json.gz рядом с копией. В базу, где уже есть лиды, скрипт ничего не пишет."""
import base64
import gzip
import json
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sqlalchemy import JSON, func, select, text  # noqa: E402

from app.db import engine  # noqa: E402
from app.models import Base  # noqa: E402

READ = {"$b": base64.b64decode, "$t": datetime.fromisoformat, "$d": date.fromisoformat}


def value(v):
    if isinstance(v, dict) and len(v) == 1 and (k := next(iter(v))) in READ:
        return READ[k](v[k])
    return v


def rows(path: Path):
    end = False
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            x = json.loads(line)
            if "end" in x:
                end = True
            else:
                yield x["t"], {k: value(v) for k, v in x["r"].items()}
    if not end:
        raise SystemExit(f"Файл не целый: {path.name}")


def main(path: Path) -> None:
    tables = {t.name: t for t in Base.metadata.sorted_tables}
    for t in tables.values():
        for c in t.columns:
            if isinstance(c.type, JSON):
                c.type = JSON(none_as_null=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:                             # всё или ничего
        if conn.scalar(select(func.count()).select_from(tables["companies"])):
            raise SystemExit("В этой базе уже есть лиды. Нужна новая пустая база.")
        conn.execute(tables["kv"].delete())
        batch, name, seen, count = [], "", set(), {}

        def save():
            if batch:
                conn.execute(tables[name].insert(), batch)
                count[name] = count.get(name, 0) + len(batch)
                batch.clear()
        for file in [path, *sorted(path.parent.glob("voice-*.json.gz"))]:
            for t, row in rows(file):
                if t not in tables:
                    continue
                if t == "note_audio_part":                   # файлы голоса немного перекрываются
                    if row["id"] in seen:
                        continue
                    seen.add(row["id"])
                if t != name or len(batch) >= (5 if t == "note_audio_part" else 200):
                    save()
                name = t
                batch.append({k: v for k, v in row.items() if k in tables[t].c})
            save()
        if engine.dialect.name == "postgresql":              # новые записи продолжат нумерацию
            for t in tables.values():
                if "id" in t.c and conn.scalar(text("select pg_get_serial_sequence(:t, 'id')"), {"t": t.name}):
                    conn.execute(text(f"select setval(pg_get_serial_sequence('{t.name}', 'id'), coalesce(max(id), 0) + 1, false) from {t.name}"))
    print("Восстановлено:", ", ".join(f"{k} {v}" for k, v in count.items()))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
