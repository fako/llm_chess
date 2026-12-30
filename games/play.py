"""
Runs games: starting them, playing moves, offering draws, resigning and running out of time. The database is the referee: every change locks the game row,
so double clicks or two open tabs can't make two moves for the same turn.

Stockfish has no say in how a game goes. Every move gets analysed in the background after it is saved (see tasks.py).
"""
import random
from enum import Enum

import chess
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.utils import timezone

from games.models import RESPONSE_TIME, Color, DrawOffer, Game, Move, Result, Status, Termination, Variant, color_name


class Outcome(Enum):
    PLAYED = "played"
    ILLEGAL = "illegal"
    NOT_YOUR_TURN = "not_your_turn"
    FINISHED = "finished"
    ANSWER_DRAW_FIRST = "answer_draw_first"


TERMINATIONS = {
    chess.Termination.CHECKMATE: Termination.CHECKMATE,
    chess.Termination.STALEMATE: Termination.STALEMATE,
    chess.Termination.INSUFFICIENT_MATERIAL: Termination.INSUFFICIENT_MATERIAL,
    chess.Termination.SEVENTYFIVE_MOVES: Termination.SEVENTYFIVE_MOVES,
    chess.Termination.FIVEFOLD_REPETITION: Termination.FIVEFOLD_REPETITION,
}


def next_number(white, black) -> int:
    """
    The number of the next game between two players, whoever plays White, or of the next solo game of one player.
    Locks the players, so two games started at once get their own number. The fixed order prevents deadlocks.
    """
    list(get_user_model().objects.select_for_update().filter(pk__in=[white.pk, black.pk]).order_by("pk"))
    last = Game.objects.filter(
        models.Q(white=white, black=black) | models.Q(white=black, black=white)
    ).aggregate(last=models.Max("number"))["last"]
    return (last or 0) + 1


@transaction.atomic
def _start_game(white, black, created_by, variant: str, chess960_number: int | None, **fields) -> Game:
    """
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
        white=white, black=black, created_by=created_by, number=next_number(white, black),
        variant=variant, chess960_number=chess960_number,
        initial_fen=board.fen(), fen=board.fen(), turn=Color.WHITE, **fields,
    )


def start_solo_game(user, variant: str = Variant.STANDARD, chess960_number: int | None = None,
                    perspective: str = Color.WHITE) -> Game:
    """
    Starts a game where the user plays both sides, seen from the perspective of their choice.
    """
    return _start_game(user, user, user, variant, chess960_number, perspective=perspective)


def start_friend_game(challenger, friend, variant: str = Variant.STANDARD, chess960_number: int | None = None) -> Game:
    """
    Starts a game between two people. Chance decides who plays White, whose time to respond starts right away.
    """
    white, black = random.sample([challenger, friend], 2)
    return _start_game(white, black, challenger, variant, chess960_number, deadline=timezone.now() + RESPONSE_TIME)


def castling_aliases(board: chess.Board) -> dict[str, str]:
    """
    Castling in Chess960 is written as the king taking its own rook, but players expect to castle by moving the king
    to where it ends up as well, like in standard chess. This maps such king moves to the castling move they stand for.
    A king that already stands on its destination, or could step there anyway, only castles by taking its rook.
    """
    if not board.chess960:
        return {}
    moves = {board.uci(move) for move in board.legal_moves}
    aliases = {}
    for move in board.legal_moves:
        if not board.is_castling(move):
            continue
        rank = chess.square_rank(move.from_square)
        kingside = chess.square_file(move.to_square) > chess.square_file(move.from_square)
        destination = chess.square(chess.FILE_NAMES.index("g" if kingside else "c"), rank)
        alias = chess.square_name(move.from_square) + chess.square_name(destination)
        if destination != move.from_square and alias not in moves:
            aliases[alias] = board.uci(move)
    return aliases


def legal_moves(board: chess.Board) -> list[str]:
    """
    The legal moves in UCI, which the board offers to players. Castling in Chess960 shows up twice: as the king taking
    its own rook, and as the king moving to where it ends up (see castling_aliases).
    """
    return [board.uci(move) for move in board.legal_moves] + list(castling_aliases(board))


def _finish(game: Game, result: str, termination: str, finished_at=None) -> None:
    game.status = Status.FINISHED
    game.result = result
    game.termination = termination
    game.finished_at = finished_at or timezone.now()
    game.deadline = None


def end_if_overdue(game: Game) -> bool:
    """
    Ends the game in favour of the opponent when the player to move ran out of time. The game ended at its deadline,
    however long it takes before somebody notices.
    """
    if not game.is_overdue:
        return False
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        is_overdue = locked.is_overdue  # a move may have come in just before the lock
        if is_overdue:
            _finish(locked, Result.BLACK if locked.turn == Color.WHITE else Result.WHITE, Termination.TIMEOUT,
                    finished_at=locked.deadline)
            locked.save()
    game.refresh_from_db()
    return is_overdue


def play_move(game: Game, user, uci: str) -> Outcome:
    """
    Plays a move for the user, when it's their turn and the move is legal. Ends the game when the move does.
    """
    from games.tasks import analyse_move

    end_if_overdue(game)
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        if not locked.is_active:
            return Outcome.FINISHED
        if not locked.is_to_move(user):
            return Outcome.NOT_YOUR_TURN
        offer = open_draw_offer(locked)
        if offer is not None and offer.offered_by_id != user.pk:
            return Outcome.ANSWER_DRAW_FIRST
        board = locked.board
        try:
            move = board.parse_uci(castling_aliases(board).get(uci, uci))
        except ValueError:
            return Outcome.ILLEGAL
        san, notation = board.san(move), board.uci(move)
        ply = len(board.move_stack) + 1
        board.push(move)
        record = Move.objects.create(game=locked, ply=ply, uci=notation, san=san, fen_after=board.fen(),
                                     played_by=user)
        locked.fen = board.fen()
        locked.turn = color_name(board.turn)
        locked.deadline = None if locked.is_solo else timezone.now() + RESPONSE_TIME
        locked.reminded_at = None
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
    end_if_overdue(game)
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


def open_draw_offer(game: Game) -> DrawOffer | None:
    """
    The draw offer of an active game that still waits for an answer.
    """
    if not game.is_active:
        return None
    return game.draw_offers.open().select_related("offered_by").first()


def can_offer_draw(game: Game, user, offer: DrawOffer | None = None) -> bool:
    """
    Players of a game against somebody else may offer a draw when no offer is open. After a rejection the same player
    waits for a move before asking again, so nobody gets asked twice about the same position.
    """
    if not game.is_active or game.is_solo or not game.is_player(user):
        return False
    if (offer or open_draw_offer(game)) is not None:
        return False
    return not game.draw_offers.filter(offered_by=user, accepted=False, ply=game.moves.count()).exists()


def offer_draw(game: Game, user, comment: str = "") -> DrawOffer | None:
    end_if_overdue(game)
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        if not can_offer_draw(locked, user):
            return None
        offer = DrawOffer.objects.create(game=locked, offered_by=user, comment=comment.strip()[:500],
                                         ply=locked.moves.count())
        locked.save(update_fields=["updated_at"])
    game.refresh_from_db()
    return offer


def answer_draw(game: Game, user, accept: bool) -> DrawOffer | None:
    """
    The opponent of the player who offered a draw accepts it, which ends the game, or rejects it, which the player
    who offered hears about by email.
    """
    from games.tasks import send_draw_rejected

    end_if_overdue(game)
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        offer = open_draw_offer(locked)
        if offer is None or not locked.is_player(user) or offer.offered_by_id == user.pk:
            return None
        offer.answered_at = timezone.now()
        offer.accepted = accept
        offer.save(update_fields=["answered_at", "accepted"])
        if accept:
            _finish(locked, Result.DRAW, Termination.AGREEMENT)
        locked.save()
        if not accept:
            transaction.on_commit(lambda: send_draw_rejected.delay(offer.pk))
    game.refresh_from_db()
    return offer


def claimable_draw(board: chess.Board) -> str | None:
    """
    The draw the player to move may claim in the position on the board: when it occurred for the third time, or after
    50 moves of both sides without a capture or a pawn move. The 75-move rule and fivefold repetition end the game by
    themselves (see play_move).
    """
    if board.is_repetition(3):
        return Termination.THREEFOLD_REPETITION
    if board.is_fifty_moves():
        return Termination.FIFTY_MOVES
    return None


def end_in_draw(game: Game, user) -> bool:
    """
    Ends a game in a draw without asking anybody: a solo game whenever its player wants, and any game when the player to
    move has a draw to claim.
    """
    end_if_overdue(game)
    with transaction.atomic():
        locked = Game.objects.select_for_update().get(pk=game.pk)
        if not locked.is_to_move(user):  # which a solo player always is
            return False
        termination = claimable_draw(locked.board)
        if termination is None and not locked.is_solo:
            return False
        _finish(locked, Result.DRAW, termination or Termination.AGREEMENT)
        locked.save()
    game.refresh_from_db()
    return True
