"""
The Celery application for this workspace.

A CeleryRuntime runs this with `celery --app web worker`, which imports
web/__init__.py and picks up the app exported there.
"""
import os
from pathlib import Path

from celery import Celery
from celery.schedules import crontab


HOME_DIR = Path(__file__).resolve().parent.parent

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "web.settings")

app = Celery("llm_chess")

# Defaults first, so any CELERY_ prefixed Django setting below can still override them. The queue is
# named after the workspace because every workspace shares one Redis.
app.conf.update(
    broker_url=os.environ.get("CELERY_BROKER_URL", "redis://redis:6379/0"),
    result_backend=os.environ.get("CELERY_RESULT_BACKEND", "redis://redis:6379/0"),
    task_default_queue="llm_chess",
    task_track_started=True,
     # Crontab schedules below are read in this timezone.
    timezone="UTC",
    # Periodic tasks, queued by beat. Each entry goes to task_default_queue unless its "options" name
    # another queue, and the worker has to consume whichever queue that is.
    beat_schedule={
        # Players have 12 to 24 hours left when they get a reminder (see games/reminders.py), so this runs every 12 hours
        "send-game-reminders": {
            "task": "games.tasks.send_reminders",
            "schedule": crontab(hour="0,12", minute=0),
        },
        "end-overdue-games": {
            "task": "games.tasks.end_overdue_games",
            "schedule": crontab(minute="*/5"),
        },
    },
    # Beat remembers when each entry last ran in this file. An absolute path in the home directory, so
    # it does not depend on where the process starts and needs no directory to be created first.
    beat_schedule_filename=str(HOME_DIR / ".celerybeat-schedule"),
)
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@app.task(bind=True, ignore_result=True)
def debug_task(self) -> str:
    """A task to prove the worker is alive. Queue it with debug_task.delay() from a Django shell."""
    return f"celery is running as {self.request.id}"
