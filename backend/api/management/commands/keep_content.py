"""Keep a copy: ``keep_content post 12 --reason "..." --by Sam``."""

from api.hiding import set_keep

from ._content import ContentCommand


class Command(ContentCommand):
    help = "Keep a copy of something, even if its author deletes it."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--stop", action="store_true", help="Let the copy be deleted as usual."
        )

    def act(self, kind, number, *, options, **why):
        set_keep(kind, number, not options["stop"], **why)
        if options["stop"]:
            return f"No longer keeping {kind} {number}."
        return f"Keeping a copy of {kind} {number}."
