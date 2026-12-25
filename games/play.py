"""
Runs games: starting them, playing moves and resigning. The database is the referee: every change locks the game row,
so double clicks or two open tabs can't make two moves for the same turn.

Stockfish has no say in how a game goes. Every move gets analysed in the background after it is saved (see tasks.py).
"""
import random
from enum import Enum

import chess
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.utils import timezone

from games.models import Color, Game, Move, Result, Status, Termination, Variant, color_name


class Outcome(Enum):
    PLAYED = "played"
    ILLEGAL = "illegal"
    NOT_YOUR_TURN = "not_your_turn"
    FINISHED = "finished"


TERMINATIONS = {
    chess.Termination.CHECKMATE: Termination.CHECKMATE,
    chess.Termination.STALEMATE: Termination.STALEMATE,
    chess.Termination.INSUFFICIENT_MATERIAL: Termination.INSUFFICIENT_MATERIAL,
    chess.Termination.SEVENTYFIVE_MOVES: Termination.SEVENTYFIVE_MOVES,
    chess.Termination.FIVEFOLD_REPETITION: Termination.FIVEFOLD_REPETITION,
}


def next_number(user) -> int:
    """
    The number of the next game the user creates. Locks the user, so two games started at once get their own number.
    """
    get_user_model().objects.select_for_update().filter(pk=user.pk).first()
    last = Game.objects.filter(created_by=user).aggregate(last=models.Max("number"))["last"]
    return (last or 0) + 1


@transaction.atomic
def start_solo_game(user, variant: str = Variant.STANDARD, chess960_number: int | None = None,
                    perspective: str = Color.WHITE) -> Game:
    """
    Starts a game where the user plays both sides, seen from the perspective of their choice.
    A Chess960 game without a number gets a random starting position.
    """
    if variant == Variant.CHESS960:
        if chess960_number is None:
            chess960_number = random.randint(0, 959)
        board = chess.Board.from_chess960_pos(chess960_number)
    else:
        chess960_number = None
        board = chess.Board()
    return Game.objects.create(
        white=user, black=user, created_by=user, number=next_number(user), perspective=perspective,
        variant=variant, chess960_number=chess960_number,
        initial_fen=board.fen(), fen=board.fen(), turn=Color.WHITE,
    )


def legal_moves(board: chess.Board) -> list[str]:
    """
    The legal moves in UCI. Castling in Chess960 is written as the king taking its own rook.
    """
    return [board.uci(move) for move in board.legal_moves]


def _finish(game: Game, result: str, termination: str) -> None:
    game.status = Status.FINISHED
    game.result = result
    game.termination = termination
    game.finished_at = timezone.now()


def play_move(game: Game, user, uci: str) -> Outcome:
    """
    Plays a move for the user, when it's their turn and the move is legal. Ends the game when the move does.
    """
    from games.tasks import analyse_move

    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        if not locked.is_active:
            return Outcome.FINISHED
        if not locked.is_to_move(user):
            return Outcome.NOT_YOUR_TURN
        board = locked.board
        try:
            move = board.parse_uci(uci)
        except ValueError:
            return Outcome.ILLEGAL
        san, notation = board.san(move), board.uci(move)
        ply = len(board.move_stack) + 1
        board.push(move)
        record = Move.objects.create(game=locked, ply=ply, uci=notation, san=san, fen_after=board.fen(),
                                     played_by=user)
        locked.fen = board.fen()
        locked.turn = color_name(board.turn)
        outcome = board.outcome()
        if outcome is not None:
            _finish(locked, outcome.result(), TERMINATIONS[outcome.termination])
        locked.save()
        transaction.on_commit(lambda: analyse_move.delay(record.pk))
    game.refresh_from_db()
    return Outcome.PLAYED


def resign(game: Game, user) -> bool:
    """
    Ends the game in favour of the opponent of the user. In a solo game the side to move resigns.
    """
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        if not locked.is_active or not locked.is_player(user):
            return False
        if locked.is_solo:
            loser = locked.turn
        else:
            loser = Color.WHITE if locked.white_id == user.pk else Color.BLACK
        _finish(locked, Result.BLACK if loser == Color.WHITE else Result.WHITE, Termination.RESIGNATION)
        locked.save()
    game.refresh_from_db()
    return True
