"""Shared by the commands that act on one piece of content."""

from django.core.management.base import BaseCommand, CommandError

from api.hiding import CannotHide
from api.models import ContentKind

KINDS = [kind for kind in ContentKind.values if kind != ContentKind.GROUP_PHOTO]


class ContentCommand(BaseCommand):
    """Finds out what, why and who, then calls ``act``."""

    def add_arguments(self, parser):
        parser.add_argument("kind", choices=KINDS)
        parser.add_argument(
            "number", type=int, help="Its number. For a profile photo or bio, theirs."
        )
        parser.add_argument(
            "--reason", required=True, help="Why. They can ask to see this."
        )
        parser.add_argument("--by", required=True, help="Your name.")

    def handle(self, *args, kind, number, reason, by, **options):
        reason, by = reason.strip(), by.strip()
        if not reason or not by:
            raise CommandError("Give a reason and your name.")
        try:
            done = self.act(
                ContentKind(kind), number, reason=reason, done_by=by, options=options
            )
        except CannotHide as problem:
            raise CommandError(str(problem)) from None
        self.stdout.write(self.style.SUCCESS(done))
