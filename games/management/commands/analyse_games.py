from django.core.management.base import BaseCommand

from games import analysis
from games.models import Move
from games.tasks import analyse_move


class Command(BaseCommand):
    help = "Analyse every move that has no Stockfish analysis yet, through the worker or right here with --now."

    def add_arguments(self, parser):
        parser.add_argument("--now", action="store_true", help="Analyse in this process instead of queueing tasks.")

    def handle(self, *args, **options):
        moves = Move.objects.filter(analysis__isnull=True).select_related("game").order_by("played_at")
        if not options["now"]:
            count = 0
            for move_id in moves.values_list("pk", flat=True):
                analyse_move.delay(move_id)
                count += 1
            self.stdout.write(f"Queued {count} moves for analysis")
            return
        count = 0
        with analysis.open_engine() as engine:
            for move in moves:
                analysis.analyse_move(move, engine=engine)
                count += 1
        self.stdout.write(f"Analysed {count} moves")
