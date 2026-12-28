"""
Stockfish's view on the moves of games, for players to learn from once a game is over.

For every move Stockfish analyses the position before the move. It lists its best moves (the "lines") and scores the
move that was played, even when that move isn't among them. Scores are from the point of view of the player who moved:
centipawns, or the number of moves to a forced mate (negative when the player gets mated).

The labels that compare Stockfish's moves to the move played are made when the analysis gets shown, so that changing
the thresholds below needs no new analysis.
"""
from pathlib import Path

import chess
import chess.engine
from django.conf import settings

from games.models import Move


LINES = 5
DEPTH = 18
MATE_SCORE = 100_000  # what a forced mate is worth in centipawns when comparing scores

BETTER = 30  # centipawns a move has to be better than the move played to count as better
MISTAKE = 150  # centipawns a move has to be worse than the move played to count as a mistake


class Label:
    PLAYED = "played"
    BEST = "best"
    BETTER = "better"
    SIMILAR = "similar"
    WORSE = "worse"
    MISTAKE = "mistake"


class EngineMissing(Exception):
    pass


def open_engine() -> chess.engine.SimpleEngine:
    path = Path(settings.STOCKFISH_PATH)
    if not path.exists():
        raise EngineMissing(f"Stockfish is not installed at {path}: run 'invoke games.install-engine'")
    engine = chess.engine.SimpleEngine.popen_uci(str(path))
    engine.configure({"Threads": settings.STOCKFISH_THREADS, "Hash": settings.STOCKFISH_HASH})
    return engine


def _score(info: chess.engine.InfoDict, color: chess.Color) -> dict:
    score = info["score"].pov(color)
    return {"cp": score.score(), "mate": score.mate()}


def _line(board: chess.Board, info: chess.engine.InfoDict) -> dict:
    move = info["pv"][0]
    return {
        "uci": board.uci(move),
        "san": board.san(move),
        **_score(info, board.turn),
        "pv": [move.uci() for move in info["pv"][:8]],
    }


def analyse_position(engine: chess.engine.SimpleEngine, board: chess.Board, played: chess.Move) -> dict:
    """
    Stockfish's best moves in a position and its score of the move that was played there.
    """
    limit = chess.engine.Limit(depth=DEPTH)
    infos = engine.analyse(board, limit, multipv=LINES)
    lines = [_line(board, info) for info in infos if info.get("pv")]
    played_uci = board.uci(played)
    played_line = next((line for line in lines if line["uci"] == played_uci), None)
    if played_line is None:
        info = engine.analyse(board, limit, root_moves=[played])
        played_line = _line(board, info)
    return {
        "engine": engine.id.get("name", "Stockfish"),
        "depth": DEPTH,
        "played": {key: played_line[key] for key in ("uci", "san", "cp", "mate")},
        "lines": lines,
    }


def analyse_move(move: Move, engine: chess.engine.SimpleEngine | None = None) -> dict:
    """
    Analyses a move and stores the analysis on it. Opens an engine of its own when none is given.
    """
    board = move.game.new_board()
    for uci in move.game.moves.filter(ply__lt=move.ply).order_by("ply").values_list("uci", flat=True):
        board.push_uci(uci)
    played = board.parse_uci(move.uci)
    if engine is None:
        with open_engine() as own_engine:
            analysis = analyse_position(own_engine, board, played)
    else:
        analysis = analyse_position(engine, board, played)
    move.analysis = analysis
    move.save(update_fields=["analysis"])
    return analysis


def comparable(score: dict) -> int:
    """
    A score as one number, where mating sooner is better and getting mated later is better.
    """
    if score.get("mate") is not None:
        mate = score["mate"]
        return MATE_SCORE - mate if mate > 0 else -MATE_SCORE - mate
    return score.get("cp") or 0


def label(line: dict, played: dict, is_best: bool) -> str:
    if line["uci"] == played["uci"]:
        return Label.PLAYED
    if is_best:
        return Label.BEST
    delta = comparable(line) - comparable(played)
    if delta >= BETTER:
        return Label.BETTER
    if delta <= -MISTAKE:
        return Label.MISTAKE
    if delta <= -BETTER:
        return Label.WORSE
    return Label.SIMILAR


def format_score(score: dict, color: str, viewpoint: str) -> str:
    """
    A score for people, from the point of view of the side at the bottom of the board, the same for every move of a game:
    +0.27 is good for that side and -0.27 for the other. M3 means that side mates in 3, -M2 that it gets mated in 2.
    Scores are stored from the point of view of the side that moved (color), so they turn around for the other side.
    """
    sign = 1 if color == viewpoint else -1
    if score.get("mate") is not None:
        mate = sign * score["mate"]
        return f"M{mate}" if mate > 0 else f"-M{-mate}"
    return f"{sign * (score.get('cp') or 0) / 100:+.2f}"


def candidates(analysis: dict | None, color: str, viewpoint: str) -> list[dict]:
    """
    The move played first, then Stockfish's moves best first, each with its label and score for display.
    Color is the side that made the move and viewpoint the side whose point of view the scores take (see format_score).
    """
    if not analysis:
        return []
    played = analysis["played"]
    rows = [{**line, "label": label(line, played, index == 0)} for index, line in enumerate(analysis["lines"])]
    rows = [{**played, "label": Label.PLAYED}] + [row for row in rows if row["label"] != Label.PLAYED]
    for row in rows:
        row["score"] = format_score(row, color, viewpoint)
    return rows
