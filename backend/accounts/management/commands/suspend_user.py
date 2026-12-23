"""Suspend an account: ``suspend_user them@example.com --reason "..." --by Sam``."""

from accounts.suspension import suspend

from ._account import AccountCommand


class Command(AccountCommand):
    help = "Suspend an account and sign it out everywhere."
    act = staticmethod(suspend)

    def done(self, user):
        return f"Suspended {user.display_name} (#{user.pk}, {user.email})."
