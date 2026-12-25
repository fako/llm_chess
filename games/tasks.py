import logging

from celery import shared_task

from games import analysis
from games.models import Move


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
