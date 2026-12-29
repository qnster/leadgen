"""Запуск программы на компьютере: поднимает платформу на 127.0.0.1 и открывает её отдельным окном.

Папка программы: app — этот репозиторий, venv — Python, data — база, очередь действий, журнал. Ставит desktop/setup.py."""
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
HOME = Path(os.getenv("LEADGEN_HOME") or CODE.parent)
DATA = HOME / "data"
PORT = int(os.getenv("LEADGEN_PORT", "8790"))
URL = f"http://127.0.0.1:{PORT}"
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
PROGRAMS = [Path(os.environ.get(k, "C:/")) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]


def ask(path: str, post: bool = False) -> dict | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(URL + path, data=b"" if post else None), timeout=3) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def running() -> bool:
    return (ask("/desktop/ping") or {}).get("app") == "leadgen-desktop"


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


def serve(log) -> subprocess.Popen:
    secret = DATA / "secret"
    if not secret.exists():
        secret.write_text(secrets.token_urlsafe(48))
    env = {k: v for k, v in os.environ.items() if k in (
        "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH",
        "COMSPEC", "PATHEXT", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "DESKTOP_SERVER")}
    env |= {"DATABASE_URL": f"sqlite:///{(DATA / 'leadgen.db').as_posix()}", "DESKTOP_DIR": str(DATA), "DESKTOP_VERSION": git("rev-parse", "HEAD:app"),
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


def update() -> None:
    """После закрытия окна, чтобы запуск был быстрым. Нет сети — обновимся в другой раз."""
    before = git("rev-parse", "HEAD")
    git("fetch", "-q", "origin", "main")
    if not before or git("rev-parse", "origin/main") == before:
        return
    git("merge", "-q", "--ff-only", "origin/main")
    need = (CODE / "requirements.txt").read_bytes()
    mark = DATA / "requirements.done"
    if not mark.exists() or mark.read_bytes() != need:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(CODE / "requirements.txt")], timeout=600, **QUIET)
        if r.returncode:                                      # библиотеки не поставились — остаёмся на прежней версии
            git("reset", "-q", "--keep", before)
            return
        mark.write_bytes(need)


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if running():
        window()
        return
    file = DATA / "log.txt"
    if file.exists() and file.stat().st_size > 2_000_000:
        file.replace(DATA / "log-old.txt")
    with open(file, "ab") as log:
        server = serve(log)
        try:
            for _ in range(240):
                if running() or server.poll() is not None:
                    break
                time.sleep(.25)
            if server.poll() is not None or not running():
                say("Программа не запустилась. Подробности в файле log.txt в папке data.")
                return
            w = window()
            if not w:
                say("Нужен браузер Chrome или Edge.")
                return
            w.wait()
            for _ in range(20):                               # последние действия успеют уйти на сервер; не успеют — уйдут при следующем запуске
                if not waiting():
                    break
                time.sleep(.5)
        finally:
            server.terminate()
            server.wait(15)
        try:
            update()
        except (OSError, subprocess.SubprocessError) as e:
            log.write(f"обновление: {e}\n".encode())


if __name__ == "__main__":
    main()
