"""Вкладка «Инфраструктура»: что где размещено. Данные лежат в базе (ключ infra), в открытый код не попадают."""
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from ..models import KV
from ..web import auth, get_db, render

router = APIRouter()


def _data(db: Session) -> dict:
    return getattr(db.get(KV, "infra"), "value", None) or {"projects": []}


@router.get("/infrastructure", response_class=HTMLResponse, dependencies=[Depends(auth)])
def infra_page(request: Request, db: Session = Depends(get_db)):
    return render(request, db, "infra.html", infra=_data(db))


def _alive(url: str) -> str:
    """ok — открывается, down — нет. Внутренние адреса сети не трогаем."""
    try:
        u = urlparse(url)
        if u.scheme != "https" or any(not ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(u.hostname, 443)):
            return "down"
        with httpx.Client(timeout=70 if u.hostname.endswith(".onrender.com") else 12, follow_redirects=False) as c, c.stream("GET", url) as r:
            return "ok" if r.status_code < 400 else "down"
    except (httpx.HTTPError, OSError, ValueError):
        return "down"


@router.get("/infrastructure/check", dependencies=[Depends(auth)])
def infra_check(db: Session = Depends(get_db)):
    """Открываются ли адреса прямо сейчас: {адрес: ok | down}."""
    urls = list(dict.fromkeys(l["url"] for p in _data(db)["projects"] for l in p.get("links", []) if l.get("check")))[:20]
    with ThreadPoolExecutor(8) as pool:
        return dict(zip(urls, pool.map(_alive, urls)))
