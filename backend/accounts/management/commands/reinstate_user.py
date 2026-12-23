"""End a suspension: ``reinstate_user them@example.com --reason "..." --by Sam``."""

from accounts.suspension import reinstate

from ._account import AccountCommand


class Command(AccountCommand):
    help = "End a suspension, so they can log in again."
    act = staticmethod(reinstate)

    def done(self, user):
        return f"{user.display_name} (#{user.pk}, {user.email}) can log in again."
