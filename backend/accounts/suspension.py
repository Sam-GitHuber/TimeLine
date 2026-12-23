"""Suspending an account and letting it back in.

See docs/reference/accounts.md § Suspension.
"""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from .models import ModerationAction


class CannotSuspend(Exception):
    """Says why, for whoever ran the command."""


def suspend(user, *, reason, done_by):
    """Lock the account and sign it out everywhere."""
    from api.views import hand_over_groups  # ``api`` imports this module.

    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=user.pk)
        if user.is_staff or user.is_superuser:
            raise CannotSuspend("That's an admin account.")
        if user.suspended_at:
            raise CannotSuspend("That account is already suspended.")
        user.is_active = False
        user.suspended_at = timezone.now()
        user.suspension_reason = reason
        user.save(update_fields=["is_active", "suspended_at", "suspension_reason"])
        # Being inactive already refuses every request they make. This is so an old
        # sign-in can't be renewed if they're let back in.
        BlacklistedToken.objects.bulk_create(
            [
                BlacklistedToken(token=token)
                for token in OutstandingToken.objects.filter(
                    user=user, expires_at__gt=timezone.now()
                )
            ],
            ignore_conflicts=True,
        )
        user.push_tokens.all().delete()
        hand_over_groups(user)
        record_action(ModerationAction.Kind.SUSPENDED, user, reason, done_by)
    return user


def reinstate(user, *, reason, done_by):
    """Let them back in. Someone who was never approved becomes approved."""
    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=user.pk)
        if not user.suspended_at:
            raise CannotSuspend("That account isn't suspended.")
        user.is_active = True
        user.suspended_at = None
        user.suspension_reason = ""
        user.save(update_fields=["is_active", "suspended_at", "suspension_reason"])
        record_action(ModerationAction.Kind.REINSTATED, user, reason, done_by)
    return user


def record_action(kind, user, reason, done_by, *, about="", user_number=None):
    ModerationAction.objects.create(
        kind=kind,
        user=user,
        user_number=user_number or user.pk,
        about=about,
        reason=reason,
        done_by=done_by,
    )
