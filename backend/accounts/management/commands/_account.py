"""Shared by the commands that act on one account."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.suspension import CannotSuspend


class AccountCommand(BaseCommand):
    """Finds the account, asks for a reason and a name, then calls ``act``."""

    def add_arguments(self, parser):
        parser.add_argument("account", help="Their email address or account number.")
        parser.add_argument(
            "--reason", required=True, help="Why. They can ask to see this."
        )
        parser.add_argument("--by", required=True, help="Your name.")

    def handle(self, *args, account, reason, by, **options):
        reason, by = reason.strip(), by.strip()
        if not reason or not by:
            raise CommandError("Give a reason and your name.")
        people = get_user_model().objects
        if account.isdigit():
            user = people.filter(pk=int(account)).first()
        else:
            user = people.filter(email__iexact=account).first()
        if user is None:
            raise CommandError(f"There's no account for {account}.")
        try:
            user = self.act(user, reason=reason, done_by=by)
        except CannotSuspend as problem:
            raise CommandError(str(problem)) from None
        self.stdout.write(self.style.SUCCESS(self.done(user)))
