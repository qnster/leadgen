"""Запуск программы на компьютере: поднимает платформу на 127.0.0.1 и открывает её отдельным окном.

Папка программы: app — этот репозиторий, venv — Python, data — база, очередь действий, журнал. Ставит desktop/setup.py."""
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
HOME = Path(os.getenv("LEADGEN_HOME") or CODE.parent)
DATA = HOME / "data"
SERVER = os.getenv("DESKTOP_SERVER", "https://leadgen-en66.onrender.com").rstrip("/")
PORT = int(os.getenv("LEADGEN_PORT", "8790"))
URL = f"http://127.0.0.1:{PORT}"
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
PROGRAMS = [Path(os.environ.get(k, "C:/")) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]


def listening() -> bool:
    """Быстрая проверка: на закрытый порт обычный запрос в Windows ждёт две секунды."""
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=.2).close()
        return True
    except OSError:
        return False


def ask(path: str, post: bool = False) -> dict | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(URL + path, data=b"" if post else None), timeout=3) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def running() -> bool:
    return listening() and (ask("/desktop/ping") or {}).get("app") == "leadgen-desktop"


def conf(key: str):
    with sqlite3.connect(DATA / "queue.db", timeout=10) as db:
        return json.loads(db.execute("SELECT v FROM conf WHERE k=?", (key,)).fetchone()[0])


def waiting() -> int:
    with sqlite3.connect(DATA / "queue.db", timeout=10) as db:
        return db.execute("SELECT count(*) FROM ops").fetchone()[0]


def git(*args, timeout=60) -> str:
    exe = shutil.which("git")
    r = subprocess.run([exe, "-C", str(CODE), *args], capture_output=True, text=True, timeout=timeout, **QUIET) if exe else None
    return r.stdout.strip() if r and r.returncode == 0 else ""


def serve(log, skip: str = "") -> subprocess.Popen:
    secret = DATA / "secret"
    if not secret.exists():
        secret.write_text(secrets.token_urlsafe(48))
    env = {k: v for k, v in os.environ.items() if k in (
        "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
        "COMSPEC", "PATHEXT", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "DESKTOP_SERVER")}
    env |= {"DATABASE_URL": f"sqlite:///{(DATA / 'leadgen.db').as_posix()}", "DESKTOP_DIR": str(DATA), "DESKTOP_VERSION": git("rev-parse", "HEAD:app/models.py", "HEAD:app/sync.py").replace("\n", "."),
            "DESKTOP_COMMIT": git("rev-parse", "HEAD"), "DESKTOP_SKIP": skip,
            "SECRET_KEY": secret.read_text(), "ADMIN_PASSWORD": secrets.token_urlsafe(24), "PUBLIC_BASE_URL": URL,
            "ENABLE_SCHEDULER": "false", "DRY_RUN": "true", "MAILBOXES_JSON": "[]", "PYTHONUTF8": "1"}
    return subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
                            cwd=CODE, env=env, stdout=log, stderr=log, **QUIET)


def window() -> subprocess.Popen | None:
    url = f"{URL}/desktop/enter?t={conf('door')}"
    for name in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
        for base in PROGRAMS:
            if (base / name).exists():
                return subprocess.Popen([str(base / name), f"--app={url}", f"--user-data-dir={DATA / 'window'}", "--no-first-run",
                                         "--no-default-browser-check", "--disable-background-mode", "--disable-features=msEdgeStartupBoost",
                                         "--window-size=1360,900"], **QUIET)
    return None


def say(text: str) -> None:
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "Лидогенератор", 0x40)


def site_version() -> str:
    """Какая версия сейчас на сайте. Сайт спит или нет сети — запускаемся с тем, что есть, а версию сверим уже в работе."""
    try:
        with urllib.request.urlopen(SERVER + "/version", timeout=3) as r:
            return str(json.load(r).get("commit") or "")
    except (OSError, ValueError):
        return ""


def news(want: str) -> str:
    """Скачивает версию сайта, программу ещё не трогает. Пусто — обновлять нечего."""
    have = git("rev-parse", "HEAD")
    if not have or not re.fullmatch(r"[0-9a-f]{7,40}", want) or have.startswith(want):
        return ""
    git("fetch", "-q", "origin", "main")
    new = git("rev-parse", "--verify", "-q", want + "^{commit}")
    # только вперёд и только то, что лежит в основной ветке
    return new if new and new != have and git("rev-list", "-1", f"{have}..{new}") and git("merge-base", new, "origin/main") == new else ""


def install(new: str) -> bool:
    before = git("rev-parse", "HEAD")
    git("merge", "-q", "--ff-only", new)
    if git("rev-parse", "HEAD") != new:
        return False
    need = (CODE / "requirements.txt").read_bytes()
    mark = DATA / "requirements.done"
    if not mark.exists() or mark.read_bytes() != need:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(CODE / "requirements.txt")], timeout=600, **QUIET)
        if r.returncode:                                      # библиотеки не поставились — остаёмся на прежней версии
            git("reset", "-q", "--keep", before)
            return False
        mark.write_bytes(need)
    return True


def up(server: subprocess.Popen) -> bool:
    for _ in range(600):
        if running() or server.poll() is not None:
            break
        time.sleep(.1)
    return server.poll() is None and running()


def stop(server: subprocess.Popen) -> None:
    server.terminate()
    server.wait(15)
    for _ in range(25):                                       # порт освобождается чуть позже, чем закрывается программа
        if not listening():
            break
        time.sleep(.1)


def swap(server: subprocess.Popen, log, want: str) -> subprocess.Popen:
    """Новая версия при открытом окне: пара секунд, страница перезагрузится сама. Не запустилась — возвращаем прежнюю."""
    before = git("rev-parse", "HEAD")
    try:
        new = news(want)
        if not new:
            return server
        stop(server)
        try:
            done = install(new)
        except (OSError, subprocess.SubprocessError) as e:
            log.write(f"обновление: {e}\n".encode())
            git("reset", "-q", "--keep", before)
            done = False
        server = serve(log, "" if done else want)
        if up(server) or not done:
            return server
        stop(server)
        git("reset", "-q", "--keep", before)
        log.write(f"версия {want} не запустилась, вернули прежнюю\n".encode())
        server = serve(log, want)
        up(server)
    except (OSError, subprocess.SubprocessError) as e:
        log.write(f"обновление: {e}\n".encode())
    return server


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if running():
        window()
        return
    file, wish = DATA / "log.txt", DATA / "update"
    if file.exists() and file.stat().st_size > 2_000_000:
        file.replace(DATA / "log-old.txt")
    with open(file, "ab", buffering=0) as log:
        wish.unlink(missing_ok=True)
        try:
            me = Path(__file__).read_bytes()
            if (new := news(site_version())) and install(new) and Path(__file__).read_bytes() != me:
                subprocess.Popen([sys.executable, str(Path(__file__).resolve())], **QUIET)   # обновился и сам запуск
                return
        except (OSError, subprocess.SubprocessError) as e:
            log.write(f"обновление: {e}\n".encode())
        server = serve(log)
        try:
            if not up(server):
                say("Программа не запустилась. Подробности в файле log.txt в папке data.")
                return
            w = window()
            if not w:
                say("Нужен браузер Chrome или Edge.")
                return
            while w.poll() is None:
                if wish.exists():                             # окно просит новую версию
                    want = wish.read_text().strip()
                    wish.unlink(missing_ok=True)
                    server = swap(server, log, want)
                time.sleep(.3)
            for _ in range(20):                               # последние действия успеют уйти на сервер; не успеют — уйдут при следующем запуске
                if not waiting():
                    break
                time.sleep(.5)
        finally:
            stop(server)


if __name__ == "__main__":
    main()
