import re
from datetime import datetime, timedelta, timezone as datetime_timezone
from pathlib import Path
from smtplib import SMTPException
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import quote

import chess
from django.conf import settings
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from waffle.testutils import override_flag

from accounts.models import User
from games import analysis, invitations, play, reminders, tasks
from games.models import RESPONSE_TIME, Color, Game, Invitation, Move, Result, Status, Termination, Variant
from games.stats import game_stats
from web.celery import app as celery_app


FOOLS_MATE = ["f2f3", "e7e5", "g2g4", "d8h4"]
CASTLE_960 = "4k3/8/8/8/8/8/8/4K2R w K - 0 1"


def create_game(**fields) -> Game:
    return Game.objects.create(number=play.next_number(fields["white"], fields["black"]), **fields)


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

    def test_games_are_numbered_per_opponent(self, delay):
        self.assertEqual([play.start_solo_game(self.user).number for _ in range(3)], [1, 2, 3])
        self.assertEqual(play.start_solo_game(self.friend).number, 1)
        self.assertEqual(self.duel().number, 1)
        self.assertEqual(play.start_friend_game(self.friend, self.user).number, 2, "whoever starts the game")
        other = User.objects.create_user("other")
        self.assertEqual(play.start_friend_game(self.user, other).number, 1)
        board = chess.Board()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Game.objects.create(number=1, white=self.friend, black=self.user, created_by=self.friend,
                                initial_fen=board.fen(), fen=board.fen())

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

    def test_chess960_castling_by_moving_the_king(self, delay):
        # The king next to its rook, as in Chess960 #143 (NRQNKRBB) once the pieces in between have moved
        fen = "4k3/8/8/8/8/8/8/1R2KR2 w KQ - 0 1"
        for king_move, rook_square, castling in (("e1g1", chess.F1, "e1f1"), ("e1c1", chess.D1, "e1b1")):
            game = create_game(white=self.user, black=self.user, created_by=self.user, variant=Variant.CHESS960,
                               initial_fen=fen, fen=fen)
            self.assertEqual(play.castling_aliases(game.board), {"e1g1": "e1f1", "e1c1": "e1b1"})
            self.assertIn(king_move, play.legal_moves(game.board))
            play_line(game, self.user, [king_move])
            move = game.moves.get()
            self.assertEqual(move.uci, castling, "the move is stored as the king taking its rook")
            self.assertIn(move.san, ("O-O", "O-O-O"))
            board = game.board
            self.assertEqual(board.piece_at(chess.square(chess.square_file(chess.parse_square(king_move[2:])), 0)),
                             chess.Piece(chess.KING, chess.WHITE))
            self.assertEqual(board.piece_at(rook_square), chess.Piece(chess.ROOK, chess.WHITE))

    def test_chess960_castling_alias_never_hides_a_king_step(self, delay):
        # With the king on f1, g1 is an ordinary step of the king, so castling only goes by taking the rook
        board = chess.Board("4k3/8/8/8/8/8/8/5K1R w K - 0 1", chess960=True)
        self.assertEqual(play.castling_aliases(board), {})
        self.assertIn("f1h1", play.legal_moves(board))
        self.assertEqual(play.castling_aliases(chess.Board()), {}, "standard chess castles with the king already")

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

    def test_chance_decides_the_colors(self, delay):
        whites = {play.start_friend_game(self.user, self.friend).white for _ in range(40)}
        self.assertEqual(whites, {self.user, self.friend})

    def test_every_move_gives_the_opponent_three_days(self, delay):
        game = play.start_friend_game(self.user, self.friend)
        self.assertAlmostEqual(game.deadline, timezone.now() + timedelta(days=3), delta=timedelta(minutes=1))
        Game.objects.filter(pk=game.pk).update(deadline=timezone.now() + timedelta(hours=1), reminded_at=timezone.now())
        play_line(game, game.white, ["e2e4"])
        self.assertAlmostEqual(game.deadline, timezone.now() + timedelta(days=3), delta=timedelta(minutes=1))
        self.assertIsNone(game.reminded_at, "the next turn gets a reminder of its own")
        play.resign(game, game.white)
        self.assertIsNone(game.deadline)
        self.assertIsNone(play.start_solo_game(self.user).deadline)

    def test_not_responding_loses_the_game(self, delay):
        game = play.start_friend_game(self.user, self.friend)
        play_line(game, game.white, ["e2e4"])
        deadline = timezone.now() - timedelta(minutes=1)
        Game.objects.filter(pk=game.pk).update(deadline=deadline)
        game.refresh_from_db()
        self.assertEqual(play.play_move(game, game.black, "e7e5"), play.Outcome.FINISHED, "this move is too late")
        self.assertEqual((game.status, game.result, game.termination),
                         (Status.FINISHED, Result.WHITE, Termination.TIMEOUT))
        self.assertEqual(game.finished_at, deadline)
        self.assertEqual(game.moves.count(), 1)
        self.assertEqual(game_stats(game.white).played, 0, "Black never made a move, so the game never started")

    def test_late_resignation_changes_nothing(self, delay):
        game = play.start_friend_game(self.user, self.friend)
        Game.objects.filter(pk=game.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        game.refresh_from_db()
        self.assertFalse(play.resign(game, game.black))
        self.assertEqual((game.result, game.termination), (Result.BLACK, Termination.TIMEOUT))

    def test_task_ends_overdue_games_only(self, delay):
        late, busy = [play.start_friend_game(self.user, self.friend) for _ in range(2)]
        solo = play.start_solo_game(self.user)
        Game.objects.filter(pk=late.pk).update(deadline=timezone.now() - timedelta(days=1))
        tasks.end_overdue_games()
        statuses = {game.pk: game.status for game in Game.objects.all()}
        self.assertEqual(statuses, {late.pk: Status.FINISHED, busy.pk: Status.ACTIVE, solo.pk: Status.ACTIVE})


@override_settings(PUBLIC_URL="https://chess.example.com")
class TestReminders(TestCase):

    NOON = datetime(2027, 1, 10, 12, tzinfo=datetime_timezone.utc)

    def setUp(self):
        self.user = User.objects.create_user("player", email="player@example.com")
        self.friend = User.objects.create_user("friend", email="friend@example.com")

    def start(self, deadline: datetime) -> Game:
        game = play.start_friend_game(self.user, self.friend)
        Game.objects.filter(pk=game.pk).update(deadline=deadline)
        game.refresh_from_db()
        return game

    def run_schedule(self, now: datetime) -> None:
        with patch("django.utils.timezone.now", return_value=now), \
                patch("games.tasks.send_reminder.delay", side_effect=tasks.send_reminder):
            tasks.send_reminders()

    def test_one_reminder_with_at_least_twelve_hours_left(self):
        # Every deadline in a day and a half, against runs that start with a different delay every time
        games = [self.start(self.NOON + timedelta(minutes=20 * step + 1)) for step in range(36 * 3, 72 * 3)]
        delays = [2, 0, 45, 1, 30, 0, 3]
        with patch("games.mail.send_reminder") as send:
            for run, delay in enumerate(delays):
                now = self.NOON + timedelta(hours=12 * run, seconds=delay)
                sent_before = send.call_count
                self.run_schedule(now)
                for call in send.call_args_list[sent_before:]:
                    left = call.args[0].deadline - now
                    self.assertGreater(left, timedelta(hours=12))
                    self.assertLess(left, timedelta(hours=24, minutes=5))
            reminded = [call.args[0].pk for call in send.call_args_list]
        self.assertCountEqual(reminded, [game.pk for game in games], "everybody gets exactly one reminder")

    def test_games_in_between_two_runs_are_not_forgotten(self):
        # At noon there are 24 hours and a second left, and the run at midnight starts two seconds late
        self.start(self.NOON + timedelta(hours=24, seconds=1))
        for now in (self.NOON, self.NOON + timedelta(hours=12, seconds=2)):
            self.run_schedule(now)
        self.assertEqual(len(mail.outbox), 1)

    def test_late_run_does_not_repeat_reminders(self):
        self.start(self.NOON + timedelta(hours=25))
        for now in (self.NOON + timedelta(hours=2), self.NOON + timedelta(hours=12)):
            self.run_schedule(now)
        self.assertEqual(len(mail.outbox), 1)

    def test_reminder_email(self):
        game = self.start(self.NOON + timedelta(hours=18))
        User.objects.filter(pk=game.white_id).update(language="nl")
        self.run_schedule(self.NOON)
        email, = mail.outbox
        self.assertEqual(email.to, [game.white.email], "White is to move")
        self.assertEqual(email.subject, f"Jij bent aan zet tegen {game.black.username.capitalize()} (partij 1)")
        self.assertIn(f"https://chess.example.com/nl/games/{game.pk}/", email.body)
        self.assertIn("18\xa0uur", email.body)
        self.assertIn("11 januari 2027 06:00 (UTC)", email.body)

    @override_settings(PUBLIC_URL="")
    def test_reminder_without_public_url(self):
        self.start(self.NOON + timedelta(hours=18))
        self.run_schedule(self.NOON)
        self.assertIn("is waiting for your move in game 1", mail.outbox[0].body)
        self.assertNotIn("/games/", mail.outbox[0].body)

    def test_no_reminder_after_a_move(self):
        game = self.start(timezone.now() + timedelta(hours=18))
        old_deadline = game.deadline
        with patch("games.tasks.analyse_move.delay"):
            play_line(game, game.white, ["e2e4"])
        self.assertFalse(reminders.remind(game.pk, old_deadline))
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_reminder_can_be_tried_again(self):
        game = self.start(timezone.now() + timedelta(hours=18))
        with patch("games.mail.send_mail", side_effect=SMTPException), self.assertRaises(SMTPException):
            reminders.remind(game.pk, game.deadline)
        self.assertTrue(reminders.remind(game.pk, game.deadline))
        self.assertFalse(reminders.remind(game.pk, game.deadline))
        self.assertEqual(len(mail.outbox), 1)

    def test_players_without_email(self):
        User.objects.update(email="")
        self.start(self.NOON + timedelta(hours=18))
        self.run_schedule(self.NOON)
        self.assertEqual(len(mail.outbox), 0)

    def test_schedule_names_existing_tasks(self):
        for entry in celery_app.conf.beat_schedule.values():
            self.assertIn(entry["task"], celery_app.tasks)


@override_settings(PUBLIC_URL="https://chess.example.com")
class TestInvitations(TestCase):

    CHALLENGE = {"email": "friend@example.com", "variant": "standard"}

    def setUp(self):
        self.user = User.objects.create_user("player", email="player@example.com")
        self.friend = User.objects.create_user("friend", email="friend@example.com")
        self.client.force_login(self.user)

    def lapse(self) -> None:
        Invitation.objects.update(created_at=timezone.now() - RESPONSE_TIME)

    def test_challenge_and_accept(self):
        response = self.client.post("/en/games/challenge/", {**self.CHALLENGE, "variant": "chess960"}, follow=True)
        self.assertRedirects(response, "/en/games/waiting/")
        self.assertContains(response, "Your invitation to friend@example.com is on its way.")
        self.assertContains(response, "Invited")
        self.assertRegex(self.client.get("/en/games/").content.decode(), r"Waiting for your opponent</span>\s*<span[^>]*>1<")
        email, = mail.outbox
        self.assertEqual(email.to, ["friend@example.com"])
        self.assertEqual(email.subject, "Player challenges you to a game of chess")
        self.assertIn("(Chess960)", email.body)
        link = re.search(r"https://chess\.example\.com(/en/games/invitations/\S+)", email.body)[1]
        self.assertContains(self.client.get(link), "The game starts once friend@example.com accepts")
        self.client.post(link)
        self.assertFalse(Game.objects.exists(), "people can't accept their own invitations")

        self.client.force_login(self.friend)
        response = self.client.get(link)
        self.assertContains(response, "Player challenges you to a game of chess")
        self.assertFalse(Game.objects.exists(), "opening the link is not enough")
        response = self.client.post(link)
        game = Game.objects.get()
        self.assertRedirects(response, f"/en/games/{game.pk}/")
        self.assertEqual({game.white, game.black}, {self.user, self.friend})
        self.assertEqual((game.created_by, game.variant), (self.user, Variant.CHESS960))
        self.assertIsNotNone(game.chess960_number)
        self.assertContains(self.client.get(f"/en/games/{game.pk}/"), "Player (game 1)")
        self.assertRedirects(self.client.get(link), f"/en/games/{game.pk}/", msg_prefix="the link leads to the game")
        self.assertRedirects(self.client.post(link), link, target_status_code=302)
        self.assertEqual(Game.objects.count(), 1)

        self.client.force_login(self.user)
        self.assertContains(self.client.get(f"/en/games/{game.pk}/"), "Friend (game 1)")
        self.assertRedirects(self.client.get(link), f"/en/games/{game.pk}/")
        self.assertNotContains(self.client.get("/en/games/waiting/"), "Invited")
        self.client.force_login(User.objects.create_user("stranger"))
        self.assertContains(self.client.get(link), "already accepted")
        self.assertEqual(self.client.get(f"/en/games/{game.pk}/").status_code, 404)

    def test_people_do_not_choose_colors(self):
        self.client.post("/en/games/challenge/", {**self.CHALLENGE, "perspective": "white", "color": "white"})
        with patch("games.play.random.sample", return_value=[self.friend, self.user]):
            game = invitations.accept(Invitation.objects.get(), self.friend)
        self.assertEqual((game.white, game.black), (self.friend, self.user))
        for user, corner in ((self.friend, "a8"), (self.user, "h1")):
            self.client.force_login(user)
            squares = re.findall(r'data-square="([a-h][1-8])"', self.client.get(f"/en/games/{game.pk}/").content.decode())
            self.assertEqual(squares[0], corner, "players see their own side at the bottom")

    def test_chosen_starting_position(self):
        self.client.post("/en/games/challenge/", {**self.CHALLENGE, "variant": "chess960", "chess960_number": "0"})
        self.assertEqual(invitations.accept(Invitation.objects.get(), self.friend).chess960_number, 0)

    def test_visitors_without_an_account(self):
        self.client.post("/nl/games/challenge/", self.CHALLENGE)
        self.assertIn("daagt je uit", mail.outbox[0].subject)
        link = f"/nl/games/invitations/{Invitation.objects.get().pk}/"
        self.assertIn(link, mail.outbox[0].body)
        self.client.logout()
        response = self.client.get(link)
        self.assertContains(response, "Player daagt je uit voor een partij schaak")
        back = quote(link, safe="")
        for page in ("signup", "login"):
            self.assertContains(response, f'href="/nl/accounts/{page}/?next={back}"', count=2,
                                msg_prefix="in the menu and on the page")
        self.assertRedirects(self.client.post(link), f"/nl/accounts/login/?next={link}")
        self.assertFalse(Game.objects.exists())
        self.client.force_login(self.friend)
        self.client.post(link)
        self.friend.refresh_from_db()
        self.assertEqual(self.friend.language, "nl", "reminders follow the language people play in")
        self.client.logout()
        self.assertRedirects(self.client.get(link), f"/nl/accounts/login/?next={link}")

    def test_lapsed_invitation(self):
        self.client.post("/en/games/challenge/", self.CHALLENGE)
        self.lapse()
        invitation = Invitation.objects.get()
        self.assertNotContains(self.client.get("/en/games/waiting/"), "Invited")
        self.client.force_login(self.friend)
        self.assertContains(self.client.get(f"/en/games/invitations/{invitation.pk}/"), "no longer valid")
        self.assertIsNone(invitations.accept(invitation, self.friend))
        self.client.force_login(self.user)
        self.assertRedirects(self.client.post("/en/games/challenge/", self.CHALLENGE), "/en/games/waiting/")

    def test_refused_challenges(self):
        def refused(message: str, **data) -> None:
            response = self.client.post("/en/games/challenge/", {**self.CHALLENGE, **data})
            self.assertContains(response, message, status_code=400, html=False)
            self.assertRegex(response.content.decode(), r'aria-labelledby="challenge-dialog-title" data-open-on-load')

        refused("This is your own email address.", email="Player@example.com")
        refused("Enter a valid email address.", email="nonsense")
        refused("less than or equal to 959", variant="chess960", chess960_number="960")
        with patch("games.mail.send_mail", side_effect=SMTPException):
            refused("send the email. Please try again later.")
        self.assertFalse(Invitation.objects.exists(), "an invitation without an email is no use to anybody")
        self.client.post("/en/games/challenge/", self.CHALLENGE)
        refused("You already invited this friend.", email="FRIEND@example.com")
        with patch("games.invitations.MAX_OPEN_INVITATIONS", 1):
            refused("too many open invitations", email="other@example.com")
        self.assertEqual(len(mail.outbox), 1)


class TestStats(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("player")
        self.friend = User.objects.create_user("friend")

    def finish(self, white, black, result: str, moves: int = 2) -> None:
        game = create_game(white=white, black=black, created_by=white, initial_fen=chess.STARTING_FEN,
                           fen=chess.STARTING_FEN, status=Status.FINISHED, result=result,
                           termination=Termination.RESIGNATION, finished_at=timezone.now())
        for ply, (uci, san) in enumerate([("e2e4", "e4"), ("e7e5", "e5")][:moves], start=1):
            Move.objects.create(game=game, ply=ply, uci=uci, san=san, fen_after=chess.STARTING_FEN,
                                played_by=white if ply % 2 else black)

    def test_win_rate_and_streak(self):
        self.finish(self.user, self.friend, Result.WHITE)  # won
        self.finish(self.friend, self.user, Result.WHITE)  # lost
        self.finish(self.friend, self.user, Result.BLACK)  # won
        self.finish(self.user, self.user, Result.BLACK)  # solo games don't count
        self.finish(self.user, self.friend, Result.WHITE)  # won
        self.finish(self.user, self.friend, Result.DRAW)  # a draw ends a streak
        self.finish(self.friend, self.user, Result.WHITE, moves=0)  # games that never started don't count,
        self.finish(self.user, self.friend, Result.BLACK, moves=1)  # nor end a streak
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
        }, "white", "white")
        self.assertEqual([(row["san"], row["label"], row["score"]) for row in rows], [
            ("a3", "played", "+0.10"), ("e4", "best", "+0.60"), ("d4", "better", "+0.45"),
            ("c4", "similar", "+0.20"), ("g4", "worse", "-0.30"), ("f3", "mistake", "-2.00"),
        ], "the move played comes first, whatever its score")

    def test_scores_keep_the_perspective_of_the_board(self):
        # 5... Bf7 of a game: Black is worse in every line, and worse still after the move played
        bf7 = {
            "played": {"uci": "g8f7", "san": "Bf7", "cp": -304, "mate": None},
            "lines": [
                {"uci": "c7c6", "san": "c6", "cp": -206, "mate": None},
                {"uci": "b8b7", "san": "Rb7", "cp": -239, "mate": None},
                {"uci": "c7c5", "san": "c5", "cp": -275, "mate": None},
            ],
        }
        rows = analysis.candidates(bf7, "black", "white")
        self.assertEqual([(row["san"], row["label"], row["score"]) for row in rows], [
            ("Bf7", "played", "+3.04"), ("c6", "best", "+2.06"), ("Rb7", "better", "+2.39"),
            ("c5", "similar", "+2.75"),
        ], "seen from White, Black's moves turn around")
        rows = analysis.candidates(bf7, "black", "black")
        self.assertEqual([row["score"] for row in rows], ["-3.04", "-2.06", "-2.39", "-2.75"])
        ne3 = {"played": {"uci": "c1e3", "san": "Ne3", "cp": 199, "mate": None}, "lines": []}
        self.assertEqual(analysis.candidates(ne3, "white", "black")[0]["score"], "-1.99",
                         "seen from Black, White's moves turn around")

    def test_mates(self):
        rows = analysis.candidates({
            "played": {"uci": "a1a2", "san": "Ra2", "cp": None, "mate": 3},
            "lines": [
                {"uci": "h1h8", "san": "Rh8#", "cp": None, "mate": 1},
                {"uci": "a1a2", "san": "Ra2", "cp": None, "mate": 3},
                {"uci": "b1b2", "san": "Rb2", "cp": 400, "mate": None},
                {"uci": "c1c2", "san": "Rc2", "cp": None, "mate": -2},
            ],
        }, "white", "white")
        self.assertEqual([(row["label"], row["score"]) for row in rows], [
            ("played", "M3"), ("best", "M1"), ("mistake", "+4.00"), ("mistake", "-M2"),
        ])
        black = {"played": {"uci": "a8a7", "san": "Ra7", "cp": None, "mate": 2}, "lines": []}
        self.assertEqual(analysis.candidates(black, "black", "white")[0]["score"], "-M2", "White gets mated in 2")
        self.assertEqual(analysis.candidates(black, "black", "black")[0]["score"], "M2", "Black mates in 2")

    def test_no_analysis_yet(self):
        self.assertEqual(analysis.candidates(None, "white", "white"), [])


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
        self.assertEqual(sum(row["label"] == "played" for row in analysis.candidates(result, move.color, "white")), 1)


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
                     "Play yourself", "Your friend's email address"):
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

    def test_game_page_checks_for_updates(self, delay):
        friend = User.objects.create_user("friend")
        game = play.start_friend_game(self.user, friend)
        if game.white_id == self.user.pk:  # make it the friend's turn
            play_line(game, self.user, ["e2e4"])
        url = f"/en/games/{game.pk}/"
        response = self.client.get(url)
        version = re.search(r'\?since=([\w-]+)"', response.content.decode()).group(1)
        self.assertContains(response, 'hx-trigger="every 10s [!document.hidden]"')
        response = self.client.get(f"{url}?since={version}", headers={"HX-Request": "true"})
        self.assertEqual(response.status_code, 204, "nothing changed, so nothing to send")
        play_line(game, friend, ["e7e5" if game.turn == "black" else "e2e4"])
        response = self.client.get(f"{url}?since={version}", headers={"HX-Request": "true"})
        self.assertContains(response, 'id="game"')
        self.assertContains(response, 'data-phase="move"', msg_prefix="the opponent moved, so it's our turn")
        play.resign(game, friend)
        response = self.client.get(f"{url}?since={version}", headers={"HX-Request": "true"})
        self.assertContains(response, "resignation")
        self.assertNotContains(response, "every 10s", msg_prefix="finished games stop checking")
        solo = play.start_solo_game(self.user)
        self.assertNotContains(self.client.get(f"/en/games/{solo.pk}/"), "every 10s")

    def test_board_shows_check_and_mate(self, delay):
        def king_square(response, square):
            return re.search(rf'data-square="{square}"[^>]*class="([^"]*)"', response.content.decode(), re.S).group(1)

        game = play.start_solo_game(self.user)
        play_line(game, self.user, ["e2e4", "f7f6", "d2d4", "g7g5"])
        self.assertNotIn("check", king_square(self.client.get(f"/en/games/{game.pk}/"), "e8"))
        play_line(game, self.user, ["d1h5"])
        response = self.client.get(f"/en/games/{game.pk}/")
        self.assertNotIn("check", king_square(response, "e8"), "fool's mate is mate, not merely check")
        self.assertIn("mate", king_square(response, "e8"))
        response = self.client.get(f"/en/games/{game.pk}/review/")
        self.assertIn("mate", king_square(response, "e8"), "the review shows it too")

        game = play.start_solo_game(self.user)
        play_line(game, self.user, ["e2e4", "d7d5", "f1b5"])
        response = self.client.get(f"/en/games/{game.pk}/")
        self.assertIn("check", king_square(response, "e8"))
        self.assertNotIn("mate", king_square(response, "e8"))
        response = self.client.get(f"/en/games/{game.pk}/?ply=2")
        self.assertNotIn("check", king_square(response, "e8"), "earlier positions show their own state")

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

    def test_time_left(self, delay):
        friend = User.objects.create_user("friend")
        with patch("games.play.random.sample", return_value=[friend, self.user]):
            game = play.start_friend_game(self.user, friend)
        Game.objects.filter(pk=game.pk).update(deadline=timezone.now() + timedelta(days=2, hours=5))
        for path in (f"/en/games/{game.pk}/", "/en/games/waiting/"):
            response = self.client.get(path)
            self.assertContains(response, "Friend (game 1)")
            self.assertContains(response, "2\xa0days left")
        Game.objects.filter(pk=game.pk).update(deadline=timezone.now())
        self.assertContains(self.client.get(f"/en/games/{game.pk}/"), "Black won · out of time",
                            msg_prefix="opening a game ends it when time is up, also without the worker")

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


@override_settings(PUBLIC_URL="https://chess.example.com")
@patch("games.tasks.analyse_move.delay")
class TestDrawOffers(TestCase):

    def setUp(self):
        self.user = User.objects.create_user("player", email="player@example.com", password="secret-password")
        self.friend = User.objects.create_user("friend", email="friend@example.com", password="secret-password")
        board = chess.Board()
        self.game = create_game(white=self.user, black=self.friend, created_by=self.user, initial_fen=board.fen(),
                                fen=board.fen(), deadline=timezone.now() + RESPONSE_TIME)
        self.url = f"/en/games/{self.game.pk}/"

    def post(self, user, path: str, data: dict) -> "HttpResponse":
        self.client.force_login(user)
        with patch("games.tasks.send_draw_rejected.delay", side_effect=tasks.send_draw_rejected), \
                self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url + path, data, headers={"HX-Request": "true"})

    def test_offer_and_reject(self, delay):
        play_line(self.game, self.user, ["e2e4"])
        response = self.post(self.user, "draw/", {"comment": "  Equal position, shall we?  "})
        self.assertContains(response, "Draw requested")
        self.assertNotContains(response, "Request draw", msg_prefix="one request at a time")
        offer = self.game.draw_offers.get()
        self.assertEqual((offer.comment, offer.ply), ("Equal position, shall we?", 1))

        self.client.force_login(self.friend)
        response = self.client.get(self.url)
        self.assertContains(response, "Draw request")
        self.assertContains(response, "Equal position, shall we?")
        self.assertContains(response, 'value="accept"')
        self.assertContains(response, 'data-phase="wait"', msg_prefix="answer before moving")
        self.assertNotContains(response, 'data-step="previous"', msg_prefix="answer instead of stepping through the game")
        self.assertEqual(play.play_move(self.game, self.friend, "e7e5"), play.Outcome.ANSWER_DRAW_FIRST)
        self.assertIsNone(play.answer_draw(self.game, self.user, accept=True), "nobody answers their own offer")

        User.objects.filter(pk=self.user.pk).update(language="nl")
        response = self.post(self.friend, "draw/answer/", {"answer": "reject"})
        self.assertContains(response, 'data-phase="move"')
        self.assertNotContains(response, "Draw request")
        offer.refresh_from_db()
        self.assertIs(offer.accepted, False)
        email, = mail.outbox
        self.assertEqual(email.to, ["player@example.com"])
        self.assertEqual(email.subject, "Friend speelt door (partij 1)")
        self.assertIn(f"https://chess.example.com/nl/games/{self.game.pk}/", email.body)

        self.assertFalse(play.can_offer_draw(self.game, self.user), "not again before another move")
        self.assertTrue(play.can_offer_draw(self.game, self.friend))
        play_line(self.game, self.friend, ["e7e5"])
        self.assertTrue(play.can_offer_draw(self.game, self.user))

    def test_offer_and_accept(self, delay):
        play_line(self.game, self.user, ["e2e4"])
        play_line(self.game, self.friend, ["e7e5"])
        self.post(self.friend, "draw/", {"comment": ""})
        response = self.post(self.user, "draw/answer/", {"answer": "accept"})
        self.assertContains(response, "Draw · by agreement")
        self.game.refresh_from_db()
        self.assertEqual((self.game.status, self.game.result, self.game.termination),
                         (Status.FINISHED, Result.DRAW, Termination.AGREEMENT))
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual((game_stats(self.user).played, game_stats(self.user).won), (1, 0))

    def test_the_opponent_sees_the_offer_come_in(self, delay):
        self.client.force_login(self.friend)
        version = re.search(r'\?since=([\w-]+)"', self.client.get(self.url).content.decode()).group(1)
        play.offer_draw(self.game, self.user, "Draw?")
        self.client.force_login(self.friend)
        response = self.client.get(f"{self.url}?since={version}", headers={"HX-Request": "true"})
        self.assertContains(response, "Draw?")

    def test_who_may_offer(self, delay):
        stranger = User.objects.create_user("stranger")
        self.assertIsNone(play.offer_draw(self.game, stranger))
        solo = play.start_solo_game(self.user)
        self.assertIsNone(play.offer_draw(solo, self.user), "no draws against yourself")
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(f"/en/games/{solo.pk}/"), "Request draw")
        play.resign(self.game, self.friend)
        self.assertIsNone(play.offer_draw(self.game, self.user), "the game is over")

    def test_end_a_solo_game_as_draw(self, delay):
        solo = play.start_solo_game(self.user)
        play_line(solo, self.user, ["e2e4"])
        self.client.force_login(self.user)
        self.assertContains(self.client.get(f"/en/games/{solo.pk}/"), "End as draw")
        response = self.client.post(f"/en/games/{solo.pk}/draw/end/", headers={"HX-Request": "true"})
        self.assertContains(response, "Draw · by agreement")
        self.assertFalse(play.end_in_draw(self.game, self.user), "games against others need a reason to claim")

    def test_claim_a_threefold_repetition(self, delay):
        shuffle = ["g1f3", "g8f6", "f3g1", "f6g8"]
        for color, uci in zip("wbwb" * 2, shuffle * 2):
            self.assertFalse(play.end_in_draw(self.game, self.user if color == "w" else self.friend))
            play_line(self.game, self.user if color == "w" else self.friend, [uci])
        self.client.force_login(self.friend)
        self.assertNotContains(self.client.get(self.url), "Claim draw", msg_prefix="only the player to move claims")
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.url), "Claim draw")
        response = self.client.post(f"{self.url}draw/end/", headers={"HX-Request": "true"})
        self.assertContains(response, "Draw · threefold repetition")
        self.assertEqual(Game.objects.get(pk=self.game.pk).termination, Termination.THREEFOLD_REPETITION)
