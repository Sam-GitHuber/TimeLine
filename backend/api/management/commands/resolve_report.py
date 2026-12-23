"""Close reports: ``resolve_report 12 13 --acted --note "..." --by Sam``."""

from django.core.management.base import BaseCommand, CommandError

from api.reports import CannotClose, close


class Command(BaseCommand):
    help = "Close reports and tell whoever made them how it went."

    def add_arguments(self, parser):
        parser.add_argument("numbers", type=int, nargs="+")
        outcome = parser.add_mutually_exclusive_group(required=True)
        outcome.add_argument(
            "--acted", action="store_true", help="You hid it or suspended someone."
        )
        outcome.add_argument(
            "--no-action", action="store_true", help="It doesn't break the rules."
        )
        parser.add_argument(
            "--note", required=True, help="Why. The reporter isn't sent this."
        )
        parser.add_argument("--by", required=True, help="Your name.")

    def handle(self, *args, numbers, acted, note, by, **options):
        note, by = note.strip(), by.strip()
        if not note or not by:
            raise CommandError("Give a note and your name.")
        try:
            closed = close(numbers, acted=acted, note=note, done_by=by)
        except CannotClose as problem:
            raise CommandError(str(problem)) from None
        for report in closed:
            self.stdout.write(self.style.SUCCESS(f"Closed report {report.pk}."))
