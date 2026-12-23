"""Delete copies of hidden content once the time to appeal has passed.

Run daily by deploy/unverified-cleanup.timer. Leaves anything marked to keep, or
with a report still open.
"""

from django.core.management.base import BaseCommand

from api.hiding import delete_old


class Command(BaseCommand):
    help = "Delete copies of hidden content that are past the time to appeal."

    def handle(self, *args, **options):
        self.stdout.write(f"Deleted {delete_old()} copies.")
