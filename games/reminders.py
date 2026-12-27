"""
Reminds players once per turn, when they have between 12 and 24 hours left to move. The schedule looks for these games
every 12 hours (see web/celery.py), so everybody gets one reminder that leaves them at least 12 hours.
"""
from datetime import datetime, timedelta

from django.utils import timezone

from games import mail
from games.models import Game, GameQuerySet, Status


NOT_BEFORE = timedelta(hours=24)
NOT_AFTER = timedelta(hours=12)
# Two runs are never exactly 12 hours apart. Looking slightly further ahead keeps games from slipping in between.
MARGIN = timedelta(minutes=5)


def games_to_remind() -> GameQuerySet:
    now = timezone.now()
    return Game.objects.filter(status=Status.ACTIVE, reminded_at__isnull=True, deadline__gt=now + NOT_AFTER,
                               deadline__lt=now + NOT_BEFORE + MARGIN)


def remind(game_id, deadline: datetime) -> bool:
    """
    Sends the reminder for the turn that ends at the deadline, unless the player moved or got the reminder already.
    """
    turn = games_to_remind().filter(pk=game_id, deadline=deadline)
    # Claiming the reminder first keeps two workers from both sending it, without locking the game while mailing
    if not turn.update(reminded_at=timezone.now()):
        return False
    game = Game.objects.select_related("white", "black").get(pk=game_id)
    if game.deadline != deadline:  # the player moved just now
        return False
    if not game.player(game.turn).email:
        return False
    try:
        mail.send_reminder(game)
    except Exception:
        Game.objects.filter(pk=game_id, deadline=deadline).update(reminded_at=None)
        raise
    return True
