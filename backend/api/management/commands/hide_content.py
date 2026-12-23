"""Hide something: ``hide_content post 12 --reason "..." --by Sam``."""

from api.hiding import hide

from ._content import ContentCommand


class Command(ContentCommand):
    help = "Hide something from everyone. Its author sees a notice."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--keep", action="store_true", help="Never delete the copy automatically."
        )

    def act(self, kind, number, *, options, **why):
        hide(kind, number, keep=options["keep"], **why)
        return f"Hidden: {kind} {number}. Undo with restore_content."
