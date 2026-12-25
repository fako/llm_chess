import re
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import chess
from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from waffle.testutils import override_flag

from accounts.models import User
from games import analysis, play
from games.models import Color, Game, Move, Result, Status, Termination, Variant
from games.stats import game_stats


FOOLS_MATE = ["f2f3", "e7e5", "g2g4", "d8h4"]
CASTLE_960 = "4k3/8/8/8/8/8/8/4K2R w K - 0 1"


def create_game(**fields) -> Game:
    return Game.objects.create(number=play.next_number(fields["created_by"]), **fields)


def play_line(game: Game, user, line: list[str]) -> None:
    for uci in line:
        assert play.play_move(game, user, uci) == play.Outcome.PLAYED, uci


@patch("games.tasks.analyse_move.delay")
class TestPlay(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("player", password="secret-password")
        self.friend = User.objects.create_user("friend", password="secret-password")

    def duel(self) -> Game:
        board = chess.Board()
        return create_game(white=self.user, black=self.friend, created_by=self.user,
                                   initial_fen=board.fen(), fen=board.fen())

    def test_start_solo_game(self, delay):
        game = play.start_solo_game(self.user)
        self.assertTrue(game.is_solo)
        self.assertEqual(game.variant, Variant.STANDARD)
        self.assertIsNone(game.chess960_number)
        self.assertEqual(game.initial_fen, chess.STARTING_FEN)
        self.assertEqual(list(Game.objects.your_move(self.user)), [game])
        self.assertFalse(Game.objects.waiting(self.user).exists())

    def test_games_are_numbered_per_user(self, delay):
        self.assertEqual([play.start_solo_game(self.user).number for _ in range(3)], [1, 2, 3])
        self.assertEqual(play.start_solo_game(self.friend).number, 1)
        self.assertEqual(self.duel().number, 4)

    def test_start_chess960_game(self, delay):
        game = play.start_solo_game(self.user, Variant.CHESS960, 123)
        self.assertEqual(game.chess960_number, 123)
        self.assertEqual(game.initial_fen, chess.Board.from_chess960_pos(123).fen())
        random_game = play.start_solo_game(self.user, Variant.CHESS960)
        self.assertTrue(0 <= random_game.chess960_number <= 959)
        self.assertEqual(random_game.initial_fen, chess.Board.from_chess960_pos(random_game.chess960_number).fen())

    def test_play_solo_game_to_mate(self, delay):
        game = play.start_solo_game(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            play_line(game, self.user, FOOLS_MATE)
        self.assertEqual(delay.call_count, 4, "every move gets analysed")
        game.refresh_from_db()
        self.assertEqual(game.status, Status.FINISHED)
        self.assertEqual(game.result, Result.BLACK)
        self.assertEqual(game.termination, Termination.CHECKMATE)
        self.assertIsNotNone(game.finished_at)
        self.assertEqual(game.fen, game.board.fen())
        self.assertEqual([move.san for move in game.moves.all()], ["f3", "e5", "g4", "Qh4#"])
        self.assertTrue(all(move.played_by == self.user for move in game.moves.all()))
        self.assertFalse(Game.objects.your_move(self.user).exists())
        self.assertEqual(list(Game.objects.finished(self.user)), [game])
        self.assertEqual(play.play_move(game, self.user, "a2a3"), play.Outcome.FINISHED)

    def test_stalemate_ends_the_game(self, delay):
        board = chess.Board("7k/8/6Q1/8/8/8/8/K7 w - - 0 1")
        game = create_game(white=self.user, black=self.user, created_by=self.user,
                                   initial_fen=board.fen(), fen=board.fen())
        play_line(game, self.user, ["g6f7"])
        self.assertEqual(game.result, Result.DRAW)
        self.assertEqual(game.termination, Termination.STALEMATE)

    def test_illegal_move(self, delay):
        game = play.start_solo_game(self.user)
        for uci in ("e2e5", "nonsense", ""):
            self.assertEqual(play.play_move(game, self.user, uci), play.Outcome.ILLEGAL)
        self.assertFalse(game.moves.exists())

    def test_turns_against_an_opponent(self, delay):
        game = self.duel()
        self.assertEqual(play.play_move(game, self.friend, "e7e5"), play.Outcome.NOT_YOUR_TURN)
        play_line(game, self.user, ["e2e4"])
        self.assertEqual(game.turn, Color.BLACK)
        self.assertEqual(play.play_move(game, self.user, "d2d4"), play.Outcome.NOT_YOUR_TURN)
        self.assertEqual(list(Game.objects.waiting(self.user)), [game])
        self.assertEqual(list(Game.objects.your_move(self.friend)), [game])
        stranger = User.objects.create_user("stranger")
        self.assertEqual(play.play_move(game, stranger, "e7e5"), play.Outcome.NOT_YOUR_TURN)

    def test_chess960_castling_takes_own_rook(self, delay):
        game = create_game(white=self.user, black=self.user, created_by=self.user, variant=Variant.CHESS960,
                                   chess960_number=None, initial_fen=CASTLE_960, fen=CASTLE_960)
        self.assertIn("e1h1", play.legal_moves(game.board))
        play_line(game, self.user, ["e1h1"])
        move = game.moves.get()
        self.assertEqual((move.uci, move.san), ("e1h1", "O-O"))
        self.assertEqual(game.board.piece_at(chess.G1), chess.Piece(chess.KING, chess.WHITE))
        standard = create_game(white=self.user, black=self.user, created_by=self.user,
                                       initial_fen=CASTLE_960, fen=CASTLE_960)
        self.assertIn("e1g1", play.legal_moves(standard.board))

    def test_resign_solo_game(self, delay):
        game = play.start_solo_game(self.user)
        play_line(game, self.user, ["e2e4"])
        self.assertTrue(play.resign(game, self.user))
        self.assertEqual(game.result, Result.WHITE, "Black was to move, so Black resigned")
        self.assertEqual(game.termination, Termination.RESIGNATION)
        self.assertFalse(play.resign(game, self.user), "a finished game can't be resigned")

    def test_resign_against_an_opponent(self, delay):
        game = self.duel()
        play_line(game, self.user, ["e2e4"])
        stranger = User.objects.create_user("stranger")
        self.assertFalse(play.resign(game, stranger))
        self.assertTrue(play.resign(game, self.user), "players may resign when it's not their turn")
        self.assertEqual(game.result, Result.BLACK)


class TestStats(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("player")
        self.friend = User.objects.create_user("friend")

    def finish(self, white, black, result: str) -> None:
        create_game(white=white, black=black, created_by=white, initial_fen=chess.STARTING_FEN,
                            fen=chess.STARTING_FEN, status=Status.FINISHED, result=result,
                            termination=Termination.RESIGNATION, finished_at=timezone.now())

    def test_win_rate_and_streak(self):
        self.finish(self.user, self.friend, Result.WHITE)  # won
        self.finish(self.friend, self.user, Result.WHITE)  # lost
        self.finish(self.friend, self.user, Result.BLACK)  # won
        self.finish(self.user, self.user, Result.BLACK)  # solo games don't count
        self.finish(self.user, self.friend, Result.WHITE)  # won
        self.finish(self.user, self.friend, Result.DRAW)  # a draw ends a streak
        self.finish(self.user, self.friend, Result.WHITE)  # won
        create_game(white=self.user, black=self.friend, created_by=self.user,
                            initial_fen=chess.STARTING_FEN, fen=chess.STARTING_FEN)  # still going
        stats = game_stats(self.user)
        self.assertEqual((stats.won, stats.played, stats.win_streak), (4, 6, 2))
        friend = game_stats(self.friend)
        self.assertEqual((friend.won, friend.played, friend.win_streak), (1, 6, 1))


class TestAnalysisLabels(TestCase):

    def test_candidates(self):
        rows = analysis.candidates({
            "played": {"uci": "a2a3", "san": "a3", "cp": 10, "mate": None},
            "lines": [
                {"uci": "e2e4", "san": "e4", "cp": 60, "mate": None},
                {"uci": "d2d4", "san": "d4", "cp": 45, "mate": None},
                {"uci": "c2c4", "san": "c4", "cp": 20, "mate": None},
                {"uci": "g2g4", "san": "g4", "cp": -30, "mate": None},
                {"uci": "f2f3", "san": "f3", "cp": -200, "mate": None},
            ],
        })
        self.assertEqual([(row["san"], row["label"], row["score"]) for row in rows], [
            ("e4", "best", "+0.60"), ("d4", "better", "+0.45"), ("c4", "similar", "+0.20"),
            ("a3", "played", "+0.10"), ("g4", "worse", "-0.30"), ("f3", "mistake", "-2.00"),
        ])

    def test_mates(self):
        rows = analysis.candidates({
            "played": {"uci": "a1a2", "san": "Ra2", "cp": None, "mate": 3},
            "lines": [
                {"uci": "h1h8", "san": "Rh8#", "cp": None, "mate": 1},
                {"uci": "a1a2", "san": "Ra2", "cp": None, "mate": 3},
                {"uci": "b1b2", "san": "Rb2", "cp": 400, "mate": None},
                {"uci": "c1c2", "san": "Rc2", "cp": None, "mate": -2},
            ],
        })
        self.assertEqual([(row["label"], row["score"]) for row in rows], [
            ("best", "M1"), ("played", "M3"), ("mistake", "+4.00"), ("mistake", "-M2"),
        ])

    def test_no_analysis_yet(self):
        self.assertEqual(analysis.candidates(None), [])


@skipUnless(Path(settings.STOCKFISH_PATH).exists(), "Stockfish is not installed: run invoke games.install-engine")
class TestStockfish(TestCase):

    def test_analyse_move(self):
        user = User.objects.create_user("player")
        game = play.start_solo_game(user, Variant.CHESS960, 123)
        with patch("games.tasks.analyse_move.delay"):
            play_line(game, user, ["a2a3"])
        move = game.moves.get()
        with patch.object(analysis, "DEPTH", 8):
            result = analysis.analyse_move(move)
        move.refresh_from_db()
        self.assertEqual(move.analysis, result)
        self.assertTrue(result["engine"].startswith("Stockfish"))
        self.assertEqual(len(result["lines"]), analysis.LINES)
        self.assertEqual(result["played"]["uci"], "a2a3")
        self.assertIsNotNone(result["played"]["cp"])
        self.assertEqual(sum(row["label"] == "played" for row in analysis.candidates(result)), 1)


@patch("games.tasks.analyse_move.delay")
class TestViews(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("player", password="secret-password")
        self.client.force_login(self.user)

    def test_pages_need_an_account(self, delay):
        self.client.logout()
        response = self.client.get("/en/games/")
        self.assertRedirects(response, "/en/accounts/login/?next=/en/games/")

    def test_index(self, delay):
        response = self.client.get("/en/games/")
        for text in ("Your move", "Waiting for your opponent", "Finished games", "Challenge a friend",
                     "Play yourself", "Under construction"):
            self.assertContains(response, text)

    def test_start_and_play(self, delay):
        response = self.client.post("/en/games/solo/", {"variant": "chess960", "chess960_number": "518",
                                                        "perspective": "black"})
        game = Game.objects.get()
        self.assertRedirects(response, f"/en/games/{game.pk}/")
        self.assertEqual((game.chess960_number, game.perspective), (518, "black"))
        response = self.client.get(f"/en/games/{game.pk}/")
        self.assertContains(response, "Game 1")
        self.assertContains(response, "Playing yourself · Chess960 #518")
        squares = re.findall(r'data-square="([a-h][1-8])"', response.content.decode())
        self.assertEqual((squares[0], squares[-1]), ("h1", "a8"), "Black is at the bottom")
        self.assertContains(response, "White to move")
        self.assertContains(response, "Resign")
        response = self.client.post(f"/en/games/{game.pk}/move/", {"move": "e2e4"}, headers={"HX-Request": "true"})
        self.assertContains(response, "Black to move")
        self.assertContains(response, 'id="game"')
        self.assertNotContains(response, "<html")
        response = self.client.post(f"/en/games/{game.pk}/move/", {"move": "e2e4"}, headers={"HX-Request": "true"})
        self.assertContains(response, "That move isn't allowed.")
        response = self.client.get("/en/games/your-move/")
        self.assertContains(response, f"/en/games/{game.pk}/")

    def test_standard_games_leave_out_the_variant(self, delay):
        self.client.post("/en/games/solo/", {"variant": "standard", "perspective": "white"})
        game = Game.objects.get()
        response = self.client.get(f"/en/games/{game.pk}/")
        self.assertContains(response, "Playing yourself ·")
        self.assertNotContains(response, "Standard chess")
        squares = re.findall(r'data-square="([a-h][1-8])"', response.content.decode())
        self.assertEqual((squares[0], squares[-1]), ("a8", "h1"), "White is at the bottom")

    def test_step_through_a_game_in_progress(self, delay):
        game = play.start_solo_game(self.user)
        play_line(game, self.user, ["e2e4", "e7e5", "g1f3"])
        response = self.client.get(f"/en/games/{game.pk}/")
        self.assertContains(response, 'data-phase="move"')
        self.assertContains(response, f'href="/en/games/{game.pk}/?ply=2"')
        self.assertNotContains(response, "Back to the current position")
        response = self.client.get(f"/en/games/{game.pk}/?ply=1", headers={"HX-Request": "true"})
        self.assertContains(response, 'data-phase="wait"', msg_prefix="no moves while looking back")
        self.assertContains(response, "data-legal='[]'")
        self.assertContains(response, "Back to the current position")
        self.assertContains(response, f'href="/en/games/{game.pk}/"', msg_prefix="the last step has the plain address")
        response = self.client.post(f"/en/games/{game.pk}/move/", {"move": "b8c6"}, headers={"HX-Request": "true"})
        self.assertContains(response, 'data-phase="move"', msg_prefix="a move shows the latest position")
        self.assertEqual(game.moves.count(), 4)

    def test_invalid_chess960_number(self, delay):
        response = self.client.post("/en/games/solo/", {"variant": "chess960", "chess960_number": "960",
                                                        "perspective": "white"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Game.objects.exists())

    def test_standard_game_ignores_number(self, delay):
        self.client.post("/en/games/solo/", {"variant": "standard", "chess960_number": "12", "perspective": "white"})
        self.assertIsNone(Game.objects.get().chess960_number)

    def test_only_players_see_a_game(self, delay):
        game = play.start_solo_game(User.objects.create_user("other"))
        self.assertEqual(self.client.get(f"/en/games/{game.pk}/").status_code, 404)
        self.assertEqual(self.client.post(f"/en/games/{game.pk}/resign/").status_code, 404)

    def test_resign_and_review(self, delay):
        game = play.start_solo_game(self.user)
        self.assertRedirects(self.client.get(f"/en/games/{game.pk}/review/"), f"/en/games/{game.pk}/",
                             msg_prefix="the analysis stays hidden while a game is on")
        play_line(game, self.user, ["e2e4", "e7e5"])
        Move.objects.filter(ply=1).update(analysis={
            "engine": "Stockfish 19", "depth": 18,
            "played": {"uci": "e2e4", "san": "e4", "cp": 30, "mate": None},
            "lines": [{"uci": "e2e4", "san": "e4", "cp": 30, "mate": None, "pv": ["e2e4"]},
                      {"uci": "h2h4", "san": "h4", "cp": -60, "mate": None, "pv": ["h2h4"]}],
        })
        response = self.client.post(f"/en/games/{game.pk}/resign/", headers={"HX-Request": "true"})
        self.assertContains(response, "Black won · resignation", msg_prefix="White was to move, so White resigned")
        self.assertContains(response, "Review with Stockfish")
        response = self.client.get("/en/games/finished/")
        self.assertContains(response, f"/en/games/{game.pk}/review/")
        response = self.client.get(f"/en/games/{game.pk}/review/?ply=1")
        self.assertContains(response, "1. e4")
        self.assertContains(response, "worse")
        self.assertContains(response, "-0.60")
        response = self.client.get(f"/en/games/{game.pk}/review/", headers={"HX-Request": "true"})
        self.assertContains(response, "still analysing")
        self.assertNotContains(response, "<html")
        response = self.client.get(f"/en/games/{game.pk}/review/?ply=0")
        self.assertContains(response, "The starting position")

    def test_hidden_without_flag(self, delay):
        for path in ("/en/", "/en/accounts/profile/"):
            response = self.client.get(path)
            self.assertNotContains(response, "/games/")
            self.assertNotContains(response, "Longest win streak")
        self.assertEqual(self.client.get("/en/games/").status_code, 200, "people with a link may still play")

    def test_superusers_see_games(self, delay):
        self.client.force_login(User.objects.create_superuser("admin", password="secret-password"))
        self.assertContains(self.client.get("/en/"), 'href="/en/games/"')

    @override_flag("games", active=True)
    def test_profile_and_menu(self, delay):
        response = self.client.get("/en/accounts/profile/")
        self.assertContains(response, "0/0")
        self.assertContains(response, "Longest win streak")
        self.assertContains(response, "Chess Fun")
        self.assertContains(response, 'href="/en/games/"')
