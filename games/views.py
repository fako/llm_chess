from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import get_language, gettext
from django.views.decorators.http import require_POST

import chess

from games import analysis, invitations, play
from games.forms import ChallengeForm, SoloGameForm
from games.models import Color, Game, Invitation, color_name


# Games are about the players in them, so every page needs an account and only players may open a game. The exception is
# the page of an invitation, which welcomes people who don't have an account yet.


def _get_game(request: HttpRequest, pk) -> Game:
    game = get_object_or_404(Game.objects.select_related("white", "black"), pk=pk)
    if not game.is_player(request.user):
        raise Http404("Not a player of this game")
    play.end_if_overdue(game)
    return game


def _remember_language(request: HttpRequest) -> None:
    """
    Reminders get sent in the language that people last played in.
    """
    language = get_language()
    if request.user.language != language:
        request.user.language = language
        request.user.save(update_fields=["language"])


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
    # The king of the side to move stands out when it's in check, and more so when it's mate
    checked = board.king(board.turn) if board.is_check() else None
    mated = checked is not None and board.is_checkmate()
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
                "is_check": square == checked and not mated,
                "is_mate": square == checked and mated,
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


def _render_index(request: HttpRequest, solo_form: SoloGameForm | None = None,
                  challenge_form: ChallengeForm | None = None, status: int = 200) -> HttpResponse:
    open_invitations = Invitation.objects.open().filter(created_by=request.user)
    return render(request, "games/index.htmx", {
        "your_move_count": Game.objects.your_move(request.user).count(),
        "waiting_count": Game.objects.waiting(request.user).count() + open_invitations.count(),
        "finished_count": Game.objects.finished(request.user).count(),
        "solo_form": solo_form or SoloGameForm(),
        "challenge_form": challenge_form or ChallengeForm(user=request.user),
    }, status=status)


@login_required
def index(request: HttpRequest) -> HttpResponse:
    return _render_index(request)


@login_required
@require_POST
def start_solo(request: HttpRequest) -> HttpResponse:
    form = SoloGameForm(request.POST)
    if not form.is_valid():
        return _render_index(request, solo_form=form, status=400)
    data = form.cleaned_data
    game = play.start_solo_game(request.user, data["variant"], data["chess960_number"], data["perspective"])
    return redirect("games:game", pk=game.pk)


REFUSALS = {
    invitations.Refusal.ALREADY_INVITED: "games.challenge.error.already_invited",
    invitations.Refusal.TOO_MANY: "games.challenge.error.too_many",
    invitations.Refusal.NOT_SENT: "games.challenge.error.not_sent",
}


@login_required
@require_POST
def challenge(request: HttpRequest) -> HttpResponse:
    form = ChallengeForm(request.POST, user=request.user)
    if form.is_valid():
        data = form.cleaned_data
        refusal = invitations.invite(request.user, data["email"], request.build_absolute_uri("/"), data["variant"],
                                     data["chess960_number"])
        if refusal is None:
            _remember_language(request)
            messages.success(request, gettext("games.challenge.sent") % {"email": data["email"]})
            return redirect("games:waiting")
        form.add_error("email", gettext(REFUSALS[refusal]))
    return _render_index(request, challenge_form=form, status=400)


def invitation(request: HttpRequest, pk) -> HttpResponse:
    """
    Where the link in the email leads to. Accepting takes a button, because mail scanners open links as well.
    Afterwards the link keeps leading its players to the game.
    """
    current = get_object_or_404(Invitation.objects.select_related("created_by", "game"), pk=pk)
    is_own = current.created_by_id == request.user.pk
    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect_to_login(request.path)
        game = invitations.accept(current, request.user)
        if game is not None:
            _remember_language(request)
            return redirect("games:game", pk=game.pk)
        return redirect("games:invitation", pk=pk)
    if current.game is not None:
        if not request.user.is_authenticated:
            return redirect_to_login(request.path)
        if current.game.is_player(request.user):
            return redirect("games:game", pk=current.game.pk)
    return render(request, "games/invitation.htmx", {"invitation": current, "is_own": is_own})


LISTS = {
    "your_move": Game.objects.your_move,
    "waiting": Game.objects.waiting,
    "finished": Game.objects.finished,
}


@login_required
def game_list(request: HttpRequest, kind: str) -> HttpResponse:
    games = LISTS[kind](request.user).select_related("white", "black")
    if kind == "finished":
        games = games.order_by("-finished_at")
    open_invitations = Invitation.objects.open().filter(created_by=request.user) if kind == "waiting" else []
    return render(request, "games/list.htmx", {"kind": kind, "games": games, "invitations": open_invitations})


def _version(game: Game, move_count: int, offer) -> str:
    """
    Changes whenever a game changes for its players: with a move, a draw offer or its answer, or when it ends.
    """
    return f"{move_count}-{game.status}-{offer.pk if offer else ''}"


def _render_game(request: HttpRequest, game: Game, error: str | None = None, latest: bool = False) -> HttpResponse:
    """
    The game at the move of the ply parameter. Players can only make a move while they look at the latest position.
    """
    moves = list(game.moves.order_by("ply"))
    offer = play.open_draw_offer(game)
    # A draw offer needs an answer before anything else, about the current position
    answer_draw = offer is not None and offer.offered_by_id != request.user.pk
    ply = len(moves) if latest or answer_draw else _ply(request, len(moves))
    board = _board_at(game, moves, ply)
    is_latest = ply == len(moves)
    can_move = is_latest and game.is_to_move(request.user) and not answer_draw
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
        "version": _version(game, len(moves), offer),
        "draw_offer": offer,
        "answer_draw": answer_draw,
        "can_offer_draw": play.can_offer_draw(game, request.user, offer),
        "can_claim_draw": can_move and not game.is_solo and play.claimable_draw(board) is not None,
    })


@login_required
def game(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    # The page of a game against somebody else asks regularly whether the game changed. Nothing changes on the page
    # as long as it didn't: htmx leaves the page alone on 204.
    if request.htmx and request.GET.get("since") == _version(current, current.moves.count(),
                                                             play.open_draw_offer(current)):
        return HttpResponse(status=204)
    return _render_game(request, current)


ERRORS = {
    play.Outcome.ILLEGAL: "games.game.error.illegal",
    play.Outcome.NOT_YOUR_TURN: "games.game.error.not_your_turn",
    play.Outcome.FINISHED: "games.game.error.finished",
    play.Outcome.ANSWER_DRAW_FIRST: "games.game.error.answer_draw_first",
}


@login_required
@require_POST
def move(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    outcome = play.play_move(current, request.user, request.POST.get("move", ""))
    _remember_language(request)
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
@require_POST
def offer_draw(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    play.offer_draw(current, request.user, request.POST.get("comment", ""))
    _remember_language(request)  # the answer comes by email
    if not request.htmx:
        return redirect("games:game", pk=pk)
    return _render_game(request, current, latest=True)


@login_required
@require_POST
def answer_draw(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    play.answer_draw(current, request.user, accept=request.POST.get("answer") == "accept")
    if not request.htmx:
        return redirect("games:game", pk=pk)
    return _render_game(request, current, latest=True)


@login_required
@require_POST
def end_in_draw(request: HttpRequest, pk) -> HttpResponse:
    current = _get_game(request, pk)
    play.end_in_draw(current, request.user)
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
    orientation = _orientation(current, request.user)
    viewpoint = color_name(orientation)  # scores are good or bad for the side at the bottom of the board
    template = "games/partials/review.htmx" if request.htmx else "games/review.htmx"
    return render(request, template, {
        "game": current,
        "ply": ply,
        "last_ply": len(moves),
        "selected": selected,
        "viewpoint": viewpoint,
        "candidates": analysis.candidates(selected.analysis, selected.color, viewpoint) if selected else [],
        "squares": _squares(board, orientation, None,
                            board.peek() if board.move_stack else None),
        "move_rows": _move_rows(moves),
    })
