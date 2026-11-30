"""Retry queued order emails. The thread stays off unless EMAIL_WORKER_ENABLED is set."""

import logging
import threading

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import get_engine
from app.notifications.service import deliver_pending

logger = logging.getLogger("autonovent.email")


def worker_loop(stop: threading.Event) -> None:
    while not stop.wait(get_settings().email_worker_interval_seconds):
        try:
            with Session(get_engine(), expire_on_commit=False) as session:
                deliver_pending(session)
        except Exception as exc:
            logger.warning("The email worker could not check the queue (%s).", exc.__class__.__name__)


def start_worker() -> threading.Event | None:
    if not get_settings().email_worker_enabled:
        return None
    stop = threading.Event()
    threading.Thread(target=worker_loop, args=(stop,), name="omniprod-email", daemon=True).start()
    return stop
