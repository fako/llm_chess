"""
Results of users against other people. Solo games never count, and neither do games that never started: games that
ended before both players made a move, like when somebody never answered an invitation they accepted.
"""
from dataclasses import dataclass

from django.db.models import Count, F

from games.models import Color, Game


STARTED_AFTER = 2  # moves, so both players made one


@dataclass
class GameStats:
    played: int = 0
    won: int = 0
    win_streak: int = 0  # the most wins in a row


def game_stats(user) -> GameStats:
    games = Game.objects.finished(user).exclude(white=F("black")).filter(white__isnull=False, black__isnull=False) \
        .alias(move_count=Count("moves")).filter(move_count__gte=STARTED_AFTER) \
        .order_by("finished_at").only("white_id", "black_id", "result")
    stats = GameStats()
    streak = 0
    for game in games:
        stats.played += 1
        color = Color.WHITE if game.white_id == user.pk else Color.BLACK
        if game.winner_color() == color:
            stats.won += 1
            streak += 1
            stats.win_streak = max(stats.win_streak, streak)
        else:
            streak = 0
    return stats
