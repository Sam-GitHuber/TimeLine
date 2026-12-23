"""Delete sign-ups whose email address was never confirmed.

Run daily by deploy/unverified-cleanup.timer. Without a confirmed address an
account can't log in, so it has nothing in it. Accounts made without signing up
(createsuperuser, seed_demo) have no EmailAddress row and are left alone, and so
is anyone who has ever confirmed one, whether or not they're active, and anyone
suspended.
"""

from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef
from django.utils import timezone

KEEP_FOR = timedelta(days=7)


class Command(BaseCommand):
    help = "Delete accounts that never confirmed their email within 7 days."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Only say how many there are."
        )

    def handle(self, *args, dry_run, **options):
        addresses = EmailAddress.objects.filter(user=OuterRef("pk"))
        accounts = get_user_model().objects.filter(
            Exists(addresses),
            ~Exists(addresses.filter(verified=True)),
            date_joined__lt=timezone.now() - KEEP_FOR,
            is_staff=False,
            suspended_at__isnull=True,
        )
        count = accounts.count()
        if dry_run:
            self.stdout.write(f"{count} unconfirmed accounts would be deleted.")
            return
        accounts.delete()
        self.stdout.write(f"Deleted {count} unconfirmed accounts.")
