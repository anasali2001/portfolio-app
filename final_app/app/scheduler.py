"""Background scheduler: syncs every user's mailbox on an interval.
Runs in-process (single uvicorn worker), so no external cron is needed —
the free keep-alive ping (see README) keeps the host awake."""
from apscheduler.schedulers.background import BackgroundScheduler

from .config import SYNC_INTERVAL_MIN
from .tracker import sync_all_users

_scheduler: BackgroundScheduler | None = None


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(sync_all_users, "interval",
                       minutes=SYNC_INTERVAL_MIN, jitter=120,
                       id="sync_all", max_instances=1, coalesce=True)
    _scheduler.start()
    return _scheduler
