"""Создаёт .env.production для сервера из локального .env.

    .\\.venv\\Scripts\\python.exe scripts\\make_prod_env.py admin.white-digital.com

Генерирует новые пароли (админка, база) и ключ сессий. Ключи API берёт из локального .env.
"""
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

if len(sys.argv) != 2 or "." not in sys.argv[1]:
    sys.exit("Укажите домен админки, например: admin.white-digital.com")
domain = sys.argv[1].strip().lower().removeprefix("https://").strip("/")

src = (ROOT / ".env").read_text(encoding="utf-8-sig")
admin_pw = secrets.token_urlsafe(14)
overrides = {
    "ADMIN_PASSWORD": admin_pw,
    "SECRET_KEY": secrets.token_urlsafe(40),
    "PUBLIC_BASE_URL": f"https://{domain}",
    "ADMIN_DOMAIN": domain,
    "POSTGRES_PASSWORD": secrets.token_urlsafe(24),
    "ENABLE_SCHEDULER": "true",
    "AI_ENABLED": None,  # убрать: на сервере AI включается, если есть ANTHROPIC_API_KEY
}
lines, seen = [], set()
for line in src.splitlines():
    m = re.match(r"^\s*#?\s*([A-Z_][A-Z0-9_]*)=", line)
    key = m.group(1) if m and not line.lstrip().startswith("# ---") else None
    if key in overrides:
        if key in seen:
            continue
        seen.add(key)
        if overrides[key] is not None:
            lines.append(f"{key}={overrides[key]}")
        continue
    lines.append(line)
for key, value in overrides.items():
    if key not in seen and value is not None:
        lines.append(f"{key}={value}")

out = ROOT / ".env.production"
out.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"Готово: {out}")
print(f"Админка будет: https://{domain}")
print("Пароль админки записан в .env.production (строка ADMIN_PASSWORD) — сохраните его в менеджер паролей.")
