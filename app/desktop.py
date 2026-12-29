"""Программа на компьютере владельца: та же платформа со своей базой, без пароля и без сети.

Действия сразу выполняются здесь и встают в очередь, очередь уходит на сервер, оттуда приходят изменения (см. sync.py).
То, что умеет только сервер (AI, рассылка, сотрудники, загрузка файлов), отправляется ему сразу и без сети недоступно.
Включается переменной DESKTOP_DIR. Слушает только 127.0.0.1, посторонние сайты и программы без ключа ничего не получат."""
import asyncio
import gzip
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import sqlite3
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx
from sqlalchemy import select, text
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import sync
from .config import settings
from .models import KV, LeadNote, User

log = logging.getLogger("desktop")
DIR = Path(os.getenv("DESKTOP_DIR") or ".")
SERVER = os.getenv("DESKTOP_SERVER", "https://leadgen-en66.onrender.com").rstrip("/")
EVERY = float(os.getenv("DESKTOP_EVERY", "45"))

HERE = re.compile(r"/leads/\d+/(status|sent|check|contact-sent|contact-add|log|no-dm|awaiting|next|deal|notfound|tags|assign)"
                  r"|/api/status/\d+|/leads/bulk-(status|assign)|/notes/(sync|audio)|/notes/\d+/hide")
ONLY_HERE = re.compile(r"/lang|/view-as/stop|/team/\d+/view-as")
FROM_SERVER = re.compile(r"/(mailing|backup|runs|settings|devices|messengers(/\d+)?)")   # страницы, которые есть смысл видеть только живыми
BETTER_LIVE = re.compile(r"/campaigns")                       # ключи и расходы знает только сервер, без сети показываем свою
COMMIT, SKIP = os.getenv("DESKTOP_COMMIT", ""), os.getenv("DESKTOP_SKIP", "")
OFFLINE = """<!doctype html><meta charset="utf-8"><title>Нет связи</title><link rel="stylesheet" href="/static/style.css">
<main style="max-width:480px;margin:15vh auto;padding:20px"><h1>Нет связи с сервером</h1><p>Этот раздел работает только с интернетом. Лиды, заметки и статистика доступны и без него.</p><p><a class="btn" href="/">К лидам</a></p></main>"""


class Box:
    """Настройки и очередь действий. Отдельный файл: полная перезапись базы его не касается."""

    def __init__(self):
        self.one = threading.RLock()                          # к файлу обращаются и окно, и обмен
        self.db = sqlite3.connect(DIR / "queue.db", check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS ops (n INTEGER PRIMARY KEY, id TEXT, at INTEGER, path TEXT, head TEXT, body BLOB, held INTEGER DEFAULT 0)")
        self.db.execute("CREATE TABLE IF NOT EXISTS conf (k TEXT PRIMARY KEY, v TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS notes (nid INTEGER PRIMARY KEY, uid TEXT)")
        if not self.get("key"):
            self.put("key", secrets.token_urlsafe(32))
        if not self.get("door"):
            self.put("door", secrets.token_urlsafe(32))

    def row(self, sql, args=()):
        with self.one:
            return self.db.execute(sql, args).fetchone()

    def do(self, sql, args=()) -> int:
        with self.one:
            return self.db.execute(sql, args).lastrowid

    def get(self, k, default=None):
        r = self.row("SELECT v FROM conf WHERE k=?", (k,))
        return json.loads(r[0]) if r else default

    def put(self, k, v):
        self.do("INSERT OR REPLACE INTO conf VALUES (?,?)", (k, json.dumps(v)))

    def add(self, path, head, body) -> int:
        return self.do("INSERT INTO ops (id, at, path, head, body) VALUES (?,?,?,?,?)",
                               (str(uuid.uuid4()), int(time.time() * 1000), path, json.dumps(head), body))

    def drop(self, n):
        self.do("DELETE FROM ops WHERE n=?", (n,))

    def waiting(self) -> int:
        return self.row("SELECT count(*) FROM ops")[0]


box: Box | None = None
turn, pushing = asyncio.Lock(), threading.Lock()
lock = asyncio.Lock()                                         # действия и запись ответа сервера не пересекаются
wake = asyncio.Event()
state = {"online": None, "linked": None, "busy": "", "rev": 0, "lost": 0, "last": None, "site": "", "asked": 0.0}


def digest() -> str:
    return hashlib.sha256(box.get("key").encode()).hexdigest()


def prepare() -> None:
    """До создания таблиц: номера новых строк на компьютере начинаются с миллиарда и не спорят с номерами сервера."""
    global box
    from sqlalchemy import event
    from .db import engine
    DIR.mkdir(parents=True, exist_ok=True)
    box = Box()
    if (v := os.getenv("DESKTOP_VERSION", "")) != box.get("version", ""):   # программа обновилась: в таблицах могли появиться новые поля
        box.put("version", v)
        box.put("epoch", "")
    for t in sync.tables().values():
        if len(t.primary_key.columns) == 1 and sync.pk(t).autoincrement is not False and sync.pk(t).type.python_type is int and not sync.pk(t).foreign_keys:
            t.dialect_options["sqlite"]["autoincrement"] = True

    @event.listens_for(engine, "connect")
    def _fast(con, _):
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=20000")


def numbers(conn) -> None:
    for name, t in sync.tables().items():
        if t.dialect_options["sqlite"]["autoincrement"]:
            if not conn.execute(text("UPDATE sqlite_sequence SET seq = max(seq, :n) WHERE name = :t"), {"n": sync.LOCAL_ID, "t": name}).rowcount:
                conn.execute(text("INSERT INTO sqlite_sequence (name, seq) VALUES (:t, :n)"), {"n": sync.LOCAL_ID, "t": name})


# ------------------------------------------------------------------ обмен

def _client(timeout=90) -> httpx.Client:
    return httpx.Client(base_url=SERVER, timeout=httpx.Timeout(timeout, connect=10), follow_redirects=False, headers={"x-device-key": box.get("key"), "accept-encoding": "identity"})


class Stop(Exception):
    pass


def _check(r: httpx.Response) -> None:
    """Ответила ли именно платформа. Render, пока просыпается, и точки Wi-Fi с входом тоже что-то отвечают."""
    if r.status_code == 403 and '"device"' in r.text[:40]:
        state["linked"] = False
        raise Stop("компьютер не подключён")
    if r.headers.get("x-device") != "ok":
        raise Stop(f"сервер ответил {r.status_code}")
    state["linked"] = True


def _path(path: str) -> str | None:
    """Заметка создана здесь, а на сервере у неё другой номер."""
    m = re.fullmatch(r"(/notes/)(\d+)(/.*)", path)
    if not m or int(m[2]) < sync.LOCAL_ID:
        return path
    from .db import SessionLocal
    row = box.row("SELECT uid FROM notes WHERE nid=?", (int(m[2]),))
    ids = box.get("ids", {})
    with SessionLocal() as db:
        n = db.get(LeadNote, int(m[2]))
        uid = n.uid if n else row and row[0]
        real = ids.get(uid) or db.scalar(select(LeadNote.id).where(LeadNote.uid == uid, LeadNote.id < sync.LOCAL_ID)) if uid else None
    return f"{m[1]}{real}{m[3]}" if real else None


def push() -> None:
    """Отправляет очередь по порядку. Сеть оборвалась — остальное уйдёт в следующий раз, дважды ничего не выполнится."""
    with pushing, _client() as c:
        while row := box.row("SELECT n, id, at, path, head, body FROM ops WHERE held < ? ORDER BY n LIMIT 1", (int(time.time()),)):
            n, op, at, path, head, body = row
            to = _path(path)
            if to is None:
                box.drop(n)
                continue
            r = c.post(to, content=body, headers={**json.loads(head), "x-op-id": op, "x-op-time": str(at)})
            if r.status_code == 425:                          # прошлая попытка ещё выполняется
                raise Stop("сервер занят")
            _check(r)
            if r.status_code == 507:                          # на сервере нет места под голос: запись бережём, пробуем через час
                box.do("UPDATE ops SET held=? WHERE n=?", (int(time.time()) + 3600, n))
                continue
            if r.status_code >= 500:
                raise Stop(f"сервер ответил {r.status_code}")
            if r.status_code >= 400:
                state["lost"] += 1
                log.warning("не принято %s: %s", to, r.status_code)
            elif path in ("/notes/sync", "/notes/audio") and (nid := _json(r).get("id")):
                uid = re.search(rb'name="uid"\r\n\r\n([0-9a-f-]{16,40})|(?:^|&)uid=([0-9a-f-]{16,40})', body)
                if uid:
                    ids = box.get("ids", {})
                    box.put("ids", dict(list({**ids, (uid[1] or uid[2]).decode(): nid}.items())[-500:]))
            box.drop(n)


def _json(r) -> dict:
    try:
        x = r.json()
        return x if isinstance(x, dict) else {}
    except ValueError:
        return {}


def fetch() -> tuple[Path, int, int]:
    """Забирает изменения в файл. Базу здесь не трогаем: сначала ответ должен прийти целиком."""
    from .db import engine
    with engine.connect() as conn:
        mark, rows = sync.touched(conn)
    left = box.waiting()
    file = DIR / "part.tmp"
    with _client(300) as c, c.stream("POST", "/api/sync", json={"since": box.get("since"), "epoch": box.get("epoch", ""),
                                                                "refresh": [] if left else rows}) as r:
        if r.headers.get("x-device") != "ok":
            r.read()
        _check(r)
        if r.status_code != 200:
            raise Stop(f"сервер ответил {r.status_code}")
        box.put("uid", int(r.headers.get("x-uid", "0")))
        state["site"] = r.headers.get("x-commit", "")
        with open(file, "wb") as f:
            for chunk in r.iter_raw():
                f.write(chunk)
    return file, mark if not left else 0, left


def write(file: Path, mark: int, left: int) -> int:
    from .db import SessionLocal, engine
    with SessionLocal() as db:
        for nid, uid in db.execute(select(LeadNote.id, LeadNote.uid).where(LeadNote.id >= sync.LOCAL_ID)):
            box.do("INSERT OR REPLACE INTO notes VALUES (?,?)", (nid, uid))
    with gzip.open(file, "rt", encoding="utf-8") as f, engine.begin() as conn:
        done = sync.apply(conn, f, mark)
        numbers(conn)
    box.put("since", done["cursor"])
    box.put("epoch", done["epoch"])
    file.unlink(missing_ok=True)
    return done["rows"]


async def once() -> None:
    async with turn:
        await _once()


async def _once() -> None:
    first = box.get("since") is None
    state["busy"] = "first" if first else "sync"
    try:
        await run_in_threadpool(push)
        file, mark, left = await run_in_threadpool(fetch)
        async with lock:
            if box.waiting() == left:                         # пока ждали ответ, ничего нового не сделали
                n = await run_in_threadpool(write, file, mark, left)
                if n and not mark:
                    state["rev"] += 1
                state["last"] = time.time()
            else:
                wake.set()
        state["online"] = True
    except (Stop, httpx.HTTPError) as e:
        state["online"] = state["linked"] is False
        log.info("обмен: %s", e)
    except Exception:
        log.exception("обмен")
        state["online"] = False
    finally:
        state["busy"] = ""


async def loop() -> None:
    while True:
        wake.clear()
        await once()
        wait = 2.5 if not state["linked"] else EVERY if state["online"] else 15
        try:
            await asyncio.wait_for(wake.wait(), wait)
            await asyncio.sleep(.4)                           # несколько нажатий подряд отправим вместе
        except asyncio.TimeoutError:
            pass


# ------------------------------------------------------------------ запросы окна

async def _body(receive) -> bytes:
    out = []
    while True:
        m = await receive()
        out.append(m.get("body", b""))
        if not m.get("more_body"):
            return b"".join(out)


def _again(body: bytes, receive):
    sent = False

    async def give():
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}
    return give


def _newer() -> bool:
    """На сайте другая версия. Не получилось обновиться — снова предложим через 10 минут."""
    site = state["site"]
    return bool(COMMIT and site and not COMMIT.startswith(site) and site != SKIP and time.time() - state["asked"] > 600)


def _public_state() -> dict:
    return {k: state[k] for k in ("online", "linked", "busy", "rev", "lost")} | {"wait": box.waiting(), "ready": box.get("since") is not None,
                                                                                "ver": COMMIT[:7], "update": _newer()}


class Desktop:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        head, path, session = dict(scope["headers"]), scope["path"], scope["session"]
        host = head.get(b"host", b"").decode("latin-1")
        if host.split(":")[0] not in ("127.0.0.1", "localhost"):   # чужой сайт, который притворился нашим адресом
            return await Response("", 421)(scope, receive, send)
        if path == "/desktop/ping":
            return await JSONResponse({"app": "leadgen-desktop"})(scope, receive, send)
        door = box.get("door")
        if path == "/desktop/enter":
            got = scope["query_string"].decode("latin-1").removeprefix("t=")
            if secrets.compare_digest(got.encode(), door.encode()):
                session["desk"] = door[:16]
                return await RedirectResponse("/", 303)(scope, receive, send)
        if path.startswith("/static/") or path in ("/sw.js", "/manifest.webmanifest"):
            return await self.app(scope, receive, send)
        if session.get("desk") != door[:16]:
            return await HTMLResponse("<!doctype html><meta charset=utf-8><p style='font:18px sans-serif;margin:15vh auto;max-width:420px'>Откройте программу «Лидогенератор» с рабочего стола.</p>", 403)(scope, receive, send)
        origin = head.get(b"origin", b"").decode("latin-1")
        if scope["method"] not in ("GET", "HEAD") and origin and urlparse(origin).netloc != host:
            return await Response("", 403)(scope, receive, send)
        if path == "/desktop/state":
            return await JSONResponse(_public_state())(scope, receive, send)
        if path == "/desktop/open":                           # ссылки наружу — в обычный браузер, где человек уже вошёл в LinkedIn и WhatsApp
            url = unquote((await _body(receive)).decode("utf-8", "ignore"))
            if urlparse(url).scheme in ("http", "https", "mailto", "tel"):
                await run_in_threadpool(webbrowser.open, url)
            return await JSONResponse({"ok": True})(scope, receive, send)
        if path == "/desktop/update" and scope["method"] == "POST":   # меняет версию launcher.py, он следит за этим файлом
            if ok := _newer():
                state["asked"] = time.time()
                (DIR / "update.tmp").write_text(state["site"])
                (DIR / "update.tmp").replace(DIR / "update")
            return await JSONResponse({"ok": ok})(scope, receive, send)
        if path == "/desktop/sync":
            wake.set()
            return await JSONResponse({"ok": True})(scope, receive, send)
        if box.get("since") is None:
            from .web import templates
            from starlette.requests import Request
            url = f"{SERVER}/devices?h={digest()}&n={quote(platform.node())}"
            return await templates.TemplateResponse(Request(scope), "desktop_start.html", {"url": url, "code": digest()[:6].upper()})(scope, receive, send)
        if not await run_in_threadpool(self._me, session):
            return await HTMLResponse("<!doctype html><meta charset=utf-8><p style='font:18px sans-serif;margin:15vh auto;max-width:420px'>Доступ закрыт: на сервере этот суперадмин заблокирован или удалён.</p>", 403)(scope, receive, send)
        method = scope["method"]
        if path in ("/login", "/logout"):
            return await RedirectResponse("/", 303)(scope, receive, send)
        if m := re.fullmatch(r"/notes/(\d{10,})(/.*)", path):  # страница открыта до обмена, номер заметки уже другой
            path = await run_in_threadpool(self._note, path, int(m[1]))
            scope = {**scope, "path": path, "raw_path": path.encode()}
        if method in ("GET", "HEAD"):
            if FROM_SERVER.fullmatch(path):
                return await self._server(scope, receive, send, b"")
            if BETTER_LIVE.fullmatch(path) and state["online"] and state["linked"]:
                return await self._server(scope, receive, send, b"", self.app)
            return await self.app(scope, receive, send)
        if ONLY_HERE.fullmatch(path):
            return await self.app(scope, receive, send)
        body = await _body(receive)
        if not HERE.fullmatch(path):
            return await self._server(scope, receive, send, body)
        keep = {k.decode(): v.decode("latin-1") for k, v in head.items() if k in (b"content-type", b"x-ajax")}
        lang = re.search(rb"(?:^|; )lang=(\w+)", head.get(b"cookie", b""))
        if lang:
            keep["cookie"] = f"lang={lang[1].decode()}"
        async with lock:
            n, code = box.add(path, keep, body), 500          # сначала в очередь: выключат компьютер — действие не пропадёт

            async def answer(m):
                nonlocal code
                if m["type"] == "http.response.start":
                    code = m["status"]
                await send(m)
            try:
                await self.app(scope, _again(body, receive), answer)
            finally:
                if code >= 400:
                    box.drop(n)
        wake.set()

    @staticmethod
    def _me(session) -> bool:
        from .db import SessionLocal
        uid = box.get("uid", 0)
        with SessionLocal() as db:
            u = db.get(User, uid) if uid else None
        if uid and not (u and u.active and u.role == "superadmin"):
            return False
        session.update(ok=True, uid=uid if u else 0, ver=(u.session_ver or 0) if u else 0)
        return True

    @staticmethod
    def _note(path: str, nid: int) -> str:
        from .db import SessionLocal
        with SessionLocal() as db:
            if db.get(LeadNote, nid):
                return path
        return _path(path) or path

    async def _server(self, scope, receive, send, body: bytes, spare=None):
        """Просим сервер и сразу забираем то, что изменилось."""
        head, method = dict(scope["headers"]), scope["method"]
        ask = {k.decode(): v.decode("latin-1") for k, v in head.items() if k in (b"content-type", b"x-ajax")}
        ask["cookie"] = "; ".join(x for x in head.get(b"cookie", b"").decode("latin-1").split("; ") if x.startswith("lang="))
        if ref := head.get(b"referer"):
            ask["referer"] = urlparse(ref.decode("latin-1")).path or "/"
        if method == "POST":
            ask |= {"x-op-id": str(uuid.uuid4()), "x-op-time": str(int(time.time() * 1000))}

        def go():
            push()                                            # сервер должен знать обо всём, что сделано раньше
            path = _path(scope["path"]) or scope["path"]
            with _client(8 if spare else 180) as c:
                r = c.request(method, path + ("?" + scope["query_string"].decode() if scope["query_string"] else ""), content=body, headers=ask)
            _check(r)
            if spare and r.status_code != 200:
                raise Stop(f"сервер ответил {r.status_code}")
            return r
        try:
            r = await run_in_threadpool(go)
        except (Stop, httpx.HTTPError):
            if spare:
                return await spare(scope, receive, send)
            if head.get(b"x-ajax") or scope["path"].startswith("/notes/"):
                return await JSONResponse({"ok": False, "why": "net", "wait": 0}, 503)(scope, receive, send)
            if method == "POST":
                scope["session"]["flash"] = "Не выполнено: для этого действия нужен интернет"
                return await RedirectResponse(ask.get("referer", "/"), 303)(scope, receive, send)
            return await HTMLResponse(OFFLINE, 503)(scope, receive, send)
        if method == "POST":
            await once()
        if r.headers.get("x-flash") and r.status_code in (302, 303):
            scope["session"]["flash"] = unquote(r.headers["x-flash"])
        out = {k: v for k, v in r.headers.items() if k in ("content-type", "content-disposition", "cache-control", "location")}
        await Response(r.content, r.status_code, out)(scope, receive, send)
