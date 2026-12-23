"""Put something back: ``restore_content post 12 --reason "..." --by Sam``."""

from api.hiding import restore

from ._content import ContentCommand


class Command(ContentCommand):
    help = "Put back something that was hidden."

    def act(self, kind, number, *, options, **why):
        restore(kind, number, **why)
        return f"Back where it was: {kind} {number}."
