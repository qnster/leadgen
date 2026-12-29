"""Сборка приложения: сессии, файлы, вход и адреса. Страницы лежат в routes/."""
from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from . import routes
from .config import BASE_DIR, settings
from .jobs import lifespan
from .sync import DeviceAccess
from .web import NeedLogin, NoAccess, Static, _need_login, _no_access, auth  # noqa: F401

app = FastAPI(title="Leadgen", lifespan=lifespan, docs_url=None, redoc_url=None)
if settings.desktop:
    from . import desktop
    desktop.prepare()
    app.add_middleware(desktop.Desktop)
else:
    app.add_middleware(DeviceAccess)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, max_age=14 * 24 * 3600,
                   https_only=settings.public_base_url.startswith("https") and not settings.desktop)
app.mount("/static", Static(directory=BASE_DIR / "app" / "static"), name="static")
app.add_exception_handler(NeedLogin, _need_login)
app.add_exception_handler(NoAccess, _no_access)
for part in routes.ALL:
    app.include_router(part.router)
