"""List new accounts and where each one stands.

``--inactive`` lists everyone who can't log in instead, however long ago they
joined, for telling apart people waiting for approval and people suspended.
"""

from datetime import timedelta

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef
from django.utils import timezone


def standing(user):
    if user.suspended_at:
        return f"suspended {user.suspended_at:%d %b %Y}: {user.suspension_reason}"
    if user.unconfirmed:
        return "email not confirmed"
    return "active" if user.is_active else "waiting for approval"


class Command(BaseCommand):
    help = "List recent sign-ups, newest first."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--inactive", action="store_true")

    def handle(self, *args, days, inactive, **options):
        addresses = EmailAddress.objects.filter(user=OuterRef("pk"))
        people = (
            get_user_model()
            .objects.annotate(
                unconfirmed=Exists(addresses) & ~Exists(addresses.filter(verified=True))
            )
            .order_by("-date_joined")
        )
        if inactive:
            people = people.filter(is_active=False)
        else:
            people = people.filter(date_joined__gte=timezone.now() - timedelta(days=days))
        for user in people:
            self.stdout.write(
                f"#{user.pk}  {user.date_joined:%d %b %Y}  {user.display_name}  "
                f"{user.email}  {standing(user)}"
            )
        self.stdout.write(f"{len(people)} accounts.")
