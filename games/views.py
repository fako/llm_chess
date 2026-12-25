from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

import chess

from games import analysis, play
from games.forms import SoloGameForm
from games.models import Color, Game


# Games are about the players in them, so every page needs an account and only players may open a game.


def _get_game(request: HttpRequest, pk) -> Game:
    game = get_object_or_404(Game.objects.select_related("white", "black"), pk=pk)
    if not game.is_player(request.user):
        raise Http404("Not a player of this game")
    return game


def _orientation(game: Game, user) -> chess.Color:
    """
    Players see their own side at the bottom. Solo games are seen from the perspective chosen at the start.
    """
    if game.is_solo:
        return chess.WHITE if game.perspective == Color.WHITE else chess.BLACK
    return chess.BLACK if game.black_id == user.pk else chess.WHITE


def _ply(request: HttpRequest, last_ply: int) -> int:
    """
    The move to show from the ply parameter, which defaults to the last move.
    """
    try:
        ply = int(request.GET.get("ply", last_ply))
    except ValueError:
        ply = last_ply
    return max(0, min(ply, last_ply))


def _board_at(game: Game, moves: list, ply: int) -> chess.Board:
    board = game.new_board()
    for previous in moves[:ply]:
        board.push_uci(previous.uci)
    return board


def _squares(board: chess.Board, orientation: chess.Color, movable: chess.Color | None,
             last_move: chess.Move | None) -> list[dict]:
    """
    The squares of a board in display order. Pieces of the movable side may be picked up.
    """
    ranks = range(7, -1, -1) if orientation == chess.WHITE else range(8)
    files = range(8) if orientation == chess.WHITE else range(7, -1, -1)
    highlighted = [last_move.from_square, last_move.to_square] if last_move else []
    squares = []
    for row, rank in enumerate(ranks):
        for column, file in enumerate(files):
            square = chess.square(file, rank)
            piece = board.piece_at(square)
            squares.append({
                "name": chess.square_name(square),
                "is_light": (file + rank) % 2 == 1,
                "piece": piece.symbol() if piece else None,
                "is_own": piece is not None and piece.color == movable,
                "rank_label": str(rank + 1) if column == 0 else None,
                "file_label": chess.FILE_NAMES[file] if row == 7 else None,
                "is_last_move": square in highlighted,
            })
    return squares


def _move_rows(moves) -> list[dict]:
    """
    The moves of a game in pairs of White and Black, as on a score sheet.
    """
    rows = []
    for move in moves:
        if move.color == Color.WHITE or not rows:
            rows.append({"number": move.move_number, "white": None, "black": None})
        rows[-1][move.color] = move
    return rows


def _render_index(request: HttpRequest, solo_form: SoloGameForm, status: int = 200) -> HttpResponse:
    return render(request, "games/index.htmx", {
        "your_move_count": Game.objects.your_move(request.user).count(),
        "waiting_count": Game.objects.waiting(request.user).count(),
        "finished_count": Game.objects.finished(request.user).count(),
        "solo_form": solo_form,
    }, status=status)


@login_required
def index(request: HttpRequest) -> HttpResponse:
    return _render_index(request, SoloGameForm())


@login_required
@require_POST
def start_solo(request: HttpRequest) -> HttpResponse:
    form = SoloGameForm(request.POST)
    if not form.is_valid():
        return _render_index(request, form, status=400)
    data = form.cleaned_data
    game = play.start_solo_game(request.user, data["variant"], data["chess960_number"], data["perspective"])
    return redirect("games:game", pk=game.pk)


LISTS = {
    "your_move": Game.objects.your_move,
    "finished": Game.objects.finished,
}


@login_required
def game_list(request: HttpRequest, kind: str) -> HttpResponse:
    games = LISTS[kind](request.user).select_related("white", "black")
    if kind == "finished":
        games = games.order_by("-finished_at")
    return render(request, "games/list.htmx", {"kind": kind, "games": games})


def _render_game(request: HttpRequest, game: Game, error: str | None = None, latest: bool = False) -> HttpResponse:
    """
    The game at the move of the ply parameter. Players can only make a move while they look at the latest position.
    """
    moves = list(game.moves.order_by("ply"))
    ply = len(moves) if latest else _ply(request, len(moves))
    board = _board_at(game, moves, ply)
    is_latest = ply == len(moves)
    can_move = is_latest and game.is_to_move(request.user)
    template = "games/partials/game.htmx" if request.htmx else "games/game.htmx"
    return render(request, template, {
        "game": game,
        "is_check": is_latest and board.is_check(),
        "is_to_move": game.is_to_move(request.user),
        "can_move": can_move,
        "legal_moves": play.legal_moves(board) if can_move else [],
        "squares": _squares(board, _orientation(game, request.user), board.turn if can_move else None,
                            board.peek() if board.move_stack else None),
        "ply": ply,
        "last_ply": len(moves),
        "move_rows": _move_rows(moves),
        "error": error,
    })


@login_required
def game(request: HttpRequest, pk) -> HttpResponse:
    return _render_game(request, _get_game(request, pk))


ERRORS = {
    play.Outcome.ILLEGAL: "games.game.error.illegal",
    play.Outcome.NOT_YOUR_TURN: "games.game.error.not_your_turn",
    play.Outcome.FINISHED: "games.game.error.finished",
}


@login_required
@require_POST
def move(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    outcome = play.play_move(current, request.user, request.POST.get("move", ""))
    if not request.htmx:
        return redirect("games:game", pk=pk)
    return _render_game(request, current, error=ERRORS.get(outcome), latest=True)


@login_required
@require_POST
def resign(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    play.resign(current, request.user)
    if not request.htmx:
        return redirect("games:game", pk=pk)
    return _render_game(request, current, latest=True)


@login_required
def review(request: HttpRequest, pk) -> HttpResponse:
    """
    Steps through a finished game with Stockfish's view on every move. The analysis stays hidden while a game is on.
    """
    current = _get_game(request, pk)
    if current.is_active:
        return redirect("games:game", pk=pk)
    moves = list(current.moves.order_by("ply"))
    ply = _ply(request, len(moves))
    board = _board_at(current, moves, ply)
    selected = moves[ply - 1] if ply else None
    template = "games/partials/review.htmx" if request.htmx else "games/review.htmx"
    return render(request, template, {
        "game": current,
        "ply": ply,
        "last_ply": len(moves),
        "selected": selected,
        "candidates": analysis.candidates(selected.analysis) if selected else [],
        "squares": _squares(board, _orientation(current, request.user), None,
                            board.peek() if board.move_stack else None),
        "move_rows": _move_rows(moves),
    })
