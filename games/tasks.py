import logging
from datetime import datetime
from smtplib import SMTPException

from celery import shared_task

from games import analysis, mail, play, reminders
from games.models import DrawOffer, Game, Move


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def analyse_move(move_id: int) -> None:
    """
    Lets Stockfish analyse a move. Moves that have an analysis already are left alone, so running twice is harmless.
    The analyse_games command queues moves that got missed, for instance while the worker was down.
    """
    move = Move.objects.select_related("game").filter(pk=move_id, analysis__isnull=True).first()
    if move is None:
        return
    try:
        analysis.analyse_move(move)
    except analysis.EngineMissing as error:
        logger.warning("Move %s is not analysed: %s", move_id, error)


@shared_task(ignore_result=True)
def end_overdue_games() -> None:
    """
    Ends the games of players who ran out of time. Opening such a game ends it as well (see views.py), so this is for
    the lists and results of players.
    """
    for game in Game.objects.overdue():
        play.end_if_overdue(game)


@shared_task(ignore_result=True)
def send_reminders() -> None:
    """
    Queues a task per reminder, so an email that fails is tried again without holding up the others.
    """
    for game_id, deadline in reminders.games_to_remind().values_list("pk", "deadline"):
        send_reminder.delay(str(game_id), deadline.isoformat())


@shared_task(ignore_result=True, autoretry_for=(SMTPException, OSError), retry_backoff=60, max_retries=5)
def send_reminder(game_id: str, deadline: str) -> None:
    reminders.remind(game_id, datetime.fromisoformat(deadline))


@shared_task(ignore_result=True, autoretry_for=(SMTPException, OSError), retry_backoff=60, max_retries=5)
def send_draw_rejected(offer_id: int) -> None:
    offer = DrawOffer.objects.select_related("game__white", "game__black", "offered_by").filter(pk=offer_id).first()
    if offer is not None and offer.offered_by.email:
        mail.send_draw_rejected(offer)
