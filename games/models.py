from uuid import uuid4

from django.conf import settings
from django.db import models

import chess


STANDARD_CHESS960_NUMBER = 518  # the standard starting position in the Chess960 numbering


class Color(models.TextChoices):
    WHITE = "white", "White"
    BLACK = "black", "Black"


class Variant(models.TextChoices):
    STANDARD = "standard", "Standard"
    CHESS960 = "chess960", "Chess960"


class Status(models.TextChoices):
    ACTIVE = "active", "Active"
    FINISHED = "finished", "Finished"


class Result(models.TextChoices):
    WHITE = "1-0", "White won"
    BLACK = "0-1", "Black won"
    DRAW = "1/2-1/2", "Draw"


class Termination(models.TextChoices):
    """
    How a game ended. All but resignation end the game by themselves, as python-chess's Board.outcome() detects them.
    """
    CHECKMATE = "checkmate", "Checkmate"
    STALEMATE = "stalemate", "Stalemate"
    INSUFFICIENT_MATERIAL = "insufficient_material", "Insufficient material"
    SEVENTYFIVE_MOVES = "seventyfive_moves", "75-move rule"
    FIVEFOLD_REPETITION = "fivefold_repetition", "Fivefold repetition"
    RESIGNATION = "resignation", "Resignation"


def color_name(color: chess.Color) -> str:
    return Color.WHITE if color == chess.WHITE else Color.BLACK


class GameQuerySet(models.QuerySet):

    def of_user(self, user) -> "GameQuerySet":
        return self.filter(models.Q(white=user) | models.Q(black=user))

    def your_move(self, user) -> "GameQuerySet":
        """
        Active games where it's the turn of the user, which includes every active solo game.
        """
        return self.filter(status=Status.ACTIVE).filter(
            models.Q(turn=Color.WHITE, white=user) | models.Q(turn=Color.BLACK, black=user)
        )

    def waiting(self, user) -> "GameQuerySet":
        """
        Active games where it's the turn of the opponent of the user.
        """
        return self.filter(status=Status.ACTIVE).filter(
            (models.Q(turn=Color.WHITE, black=user) & ~models.Q(white=user)) |
            (models.Q(turn=Color.BLACK, white=user) & ~models.Q(black=user))
        )

    def finished(self, user) -> "GameQuerySet":
        return self.filter(status=Status.FINISHED).of_user(user)


class Game(models.Model):
    """
    A game between two users, or of a user against themselves when both seats belong to the same user.
    The moves are the history of the game: fen and turn are copies of where they lead to, for quick lists.
    """
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    white = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="games_as_white", help_text="Empty while the seat is still open.")
    black = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="games_as_black", help_text="Empty while the seat is still open.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_games")
    number = models.PositiveIntegerField(help_text="Counts the games of the user who created them: Game 1, Game 2 …")
    perspective = models.CharField(max_length=5, choices=Color.choices, default=Color.WHITE,
                                   help_text="The side at the bottom of the board in a solo game. "
                                             "In other games players see their own side at the bottom.")
    variant = models.CharField(max_length=10, choices=Variant.choices, default=Variant.STANDARD)
    chess960_number = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="The official number (0-959) of the starting position of a Chess960 game."
    )
    initial_fen = models.CharField(max_length=100)
    fen = models.CharField(max_length=100, help_text="The current position.")
    turn = models.CharField(max_length=5, choices=Color.choices, default=Color.WHITE,
                            help_text="The side to move in the current position.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    result = models.CharField(max_length=7, choices=Result.choices, blank=True)
    termination = models.CharField(max_length=25, choices=Termination.choices, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    objects = GameQuerySet.as_manager()

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["status", "white", "turn"], name="game_status_white_turn"),
            models.Index(fields=["status", "black", "turn"], name="game_status_black_turn"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["created_by", "number"], name="unique_game_number"),
            models.CheckConstraint(
                condition=models.Q(chess960_number__isnull=True) | models.Q(chess960_number__lte=959),
                name="game_chess960_number_range",
            ),
        ]

    def __str__(self) -> str:
        return f"Game {self.number} of {self.created_by}"

    @property
    def is_solo(self) -> bool:
        return self.white_id is not None and self.white_id == self.black_id

    @property
    def is_chess960(self) -> bool:
        return self.variant == Variant.CHESS960

    @property
    def is_active(self) -> bool:
        return self.status == Status.ACTIVE

    def new_board(self) -> chess.Board:
        return chess.Board(self.initial_fen, chess960=self.is_chess960)

    @property
    def board(self) -> chess.Board:
        """
        The current position with its history, rebuilt from the moves, so that repetitions are known.
        """
        board = self.new_board()
        for uci in self.moves.order_by("ply").values_list("uci", flat=True):
            board.push_uci(uci)
        return board

    def player(self, color: str):
        return self.white if color == Color.WHITE else self.black

    def is_player(self, user) -> bool:
        return user.pk is not None and user.pk in (self.white_id, self.black_id)

    def is_to_move(self, user) -> bool:
        player_id = self.white_id if self.turn == Color.WHITE else self.black_id
        return self.is_active and user.pk is not None and player_id == user.pk

    def opponent(self, user):
        """
        The other player of a game, which is the user themselves in a solo game.
        """
        return self.black if self.white_id == user.pk else self.white

    def winner_color(self) -> str | None:
        if self.result == Result.WHITE:
            return Color.WHITE
        if self.result == Result.BLACK:
            return Color.BLACK
        return None


class Move(models.Model):
    """
    A move in a game. Stockfish analyses the position before the move in the background (see analysis.py), so the
    analysis stays empty for a moment after the move was made.
    """
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="moves")
    ply = models.PositiveSmallIntegerField(help_text="1 is the first move of White, 2 the first move of Black.")
    uci = models.CharField(max_length=5)
    san = models.CharField(max_length=10)
    fen_after = models.CharField(max_length=100)
    played_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="game_moves")
    played_at = models.DateTimeField(auto_now_add=True)
    analysis = models.JSONField(
        null=True, blank=True,
        help_text="Stockfish's best moves in the position before this move and its score of the move played.",
    )

    class Meta:
        ordering = ["game", "ply"]
        constraints = [
            models.UniqueConstraint(fields=["game", "ply"], name="unique_game_move_ply"),
        ]

    def __str__(self) -> str:
        return f"{self.move_number}{'.' if self.color == Color.WHITE else '...'} {self.san}"

    @property
    def color(self) -> str:
        """
        The side that made the move. Games start from a starting position, so White makes the odd moves.
        """
        return Color.WHITE if self.ply % 2 == 1 else Color.BLACK

    @property
    def move_number(self) -> int:
        return (self.ply + 1) // 2
