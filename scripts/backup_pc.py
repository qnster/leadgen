"""Ежедневная копия базы на этот компьютер. Планировщик Windows запускает его каждый час, копия делается раз в день. Нужен только обычный Python.

Папка: Документы/Leadgen backups. Ключ скачивается в платформе: Команда → «⋯» → «Копия базы»."""
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

URL = os.getenv("LEADGEN_URL", "https://leadgen-en66.onrender.com")
HOME = Path.home()
FOLDER = Path(os.getenv("LEADGEN_BACKUPS", HOME / "Documents" / "Leadgen backups"))
DOWNLOADS = Path(os.getenv("LEADGEN_DOWNLOADS", HOME / "Downloads"))
DAILY, MONTHLY = 30, 12                                      # сколько копий храним


def log(text: str) -> None:
    line, file = f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}", FOLDER / "log.txt"
    old = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    if not old or old[-1][20:] != text:                      # запуск каждый час, одно и то же не повторяем
        file.write_text("\n".join([*old[-400:], line]) + "\n", encoding="utf-8")
    if sys.stdout:
        print(line)


def key() -> str:
    """Свежий ключ из «Загрузок» переносим в папку копий."""
    mine = FOLDER / "backup.key"
    found = sorted(DOWNLOADS.glob("leadgen-backup*.key"), key=lambda p: p.stat().st_mtime)
    if found:
        mine.write_text(found[-1].read_text(encoding="ascii").strip(), encoding="ascii")
        for p in found:
            p.unlink()
    return mine.read_text(encoding="ascii") if mine.exists() else ""


def ask(path: str, k: str, data: bytes | None = None):
    return urllib.request.urlopen(urllib.request.Request(URL + path, data=data, headers={"X-Backup-Key": k}), timeout=300)


def check(path: Path) -> tuple[dict, int]:
    """Файл цел, если дочитывается до строки «end» и число строк совпало. Возвращает количества и последний номер."""
    count, last, end = {}, 0, None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            if "end" in row:
                end = row["end"]
            else:
                count[row["t"]] = count.get(row["t"], 0) + 1
                last = row["r"].get("id") or last
    if end is None or any(count.get(t, 0) != n for t, n in end.items()):
        raise ValueError("копия пришла не целиком")
    return end, last


def fetch(path: str, k: str) -> tuple[Path, dict, int]:
    tmp = FOLDER / "part.tmp"
    with ask(path, k) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 16):
            f.write(chunk)
    return tmp, *check(tmp)


def clean() -> None:
    """Храним 30 последних дней и по одной копии за 12 месяцев. Голос не удаляем никогда."""
    days = sorted(p for p in FOLDER.glob("leadgen-*.json.gz") if re.fullmatch(r"leadgen-\d{4}-\d\d-\d\d\.json\.gz", p.name))
    first = {}
    for p in days:
        first.setdefault(p.name[8:15], p)
    keep = {*days[-DAILY:], *[first[m] for m in sorted(first)[-MONTHLY:]]}
    for p in days:
        if p not in keep:
            p.unlink()


def run() -> int:
    FOLDER.mkdir(parents=True, exist_ok=True)
    fresh = any(DOWNLOADS.glob("leadgen-backup*.key"))
    k = key()
    if not fresh and (FOLDER / f"leadgen-{date.today()}.json.gz").exists():
        return 0                                             # сегодня уже есть
    if not k:
        log("нет ключа: скачайте его в платформе, «Команда» → «⋯» → «Копия базы»")
        return 2
    why = ""
    for attempt in range(4):                                 # бесплатный сервер просыпается до минуты
        try:
            tmp, count, _ = fetch("/api/backup", k)
            if not count.get("companies"):
                raise ValueError("в копии нет ни одного лида, прежние копии не трогаю")
            file = FOLDER / f"leadgen-{date.today()}.json.gz"
            tmp.replace(file)
            seen = [int(m[1]) for p in FOLDER.glob("voice-*.json.gz") if (m := re.search(r"-(\d+)\.json", p.name))]
            after = max(0, max(seen, default=0) - 20)        # с запасом: номера могут сохраниться не по порядку
            tmp, voice, last = fetch(f"/api/backup?after={after}", k)
            if last > max(seen, default=0):
                tmp.replace(FOLDER / f"voice-{after + 1}-{last}.json.gz")
            else:
                tmp.unlink()
            size = file.stat().st_size
            ask("/api/backup/done", k, urllib.parse.urlencode({"size": size}).encode()).read()
            clean()
            log(f"готово: лидов {count['companies']}, заметок {count.get('lead_notes', 0)}, {size / 1048576:.1f} МБ")
            return 0
        except urllib.error.HTTPError as e:
            why = f"сервер ответил {e.code}"
            if e.code == 403:
                log("ключ не подошёл: скачайте новый в платформе")
                return 3
        except (OSError, EOFError, ValueError) as e:
            why = str(e)
        if attempt < 3:
            time.sleep(float(os.getenv("LEADGEN_WAIT", "30")))
    log("не получилось: " + why)
    return 1


if __name__ == "__main__":
    sys.exit(run())
