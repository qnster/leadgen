"""Расписание для сервера (ENABLE_SCHEDULER=true)."""
from apscheduler.schedulers.background import BackgroundScheduler

from .pipeline import run_scheduled as run


def start() -> BackgroundScheduler:
    s = BackgroundScheduler(timezone="UTC")
    s.add_job(run, "cron", args=["collect_appstore"], hour=4, minute=0, id="appstore")
    s.add_job(run, "cron", args=["collect_funding"], hour=4, minute=15, id="funding")
    s.add_job(run, "cron", args=["collect_hn"], hour=3, minute=30, id="hn")
    s.add_job(run, "cron", args=["collect_yc"], day_of_week="mon", hour=3, minute=45, id="yc")
    s.add_job(run, "cron", args=["collect_jobs"], hour=4, minute=30, id="jobs")
    s.add_job(run, "cron", args=["collect_tenders"], hour=5, minute=0, id="tenders")
    s.add_job(run, "cron", args=["process"], hour="5-23/2", minute=0, id="process")
    s.add_job(run, "cron", args=["collect_local"], day_of_week="mon", hour=3, minute=0, id="local")
    s.add_job(run, "interval", args=["messenger"], minutes=15, id="messenger")
    s.add_job(run, "interval", args=["send"], minutes=15, id="send")
    s.add_job(run, "interval", args=["poll"], minutes=20, id="poll")
    s.start()
    return s
