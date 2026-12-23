"""Site-wide daily totals for sign-ups and the emails they send.

Sign-up codes and password resets share one allowance with the email provider,
so sign-ups stop well before using it up and leave the rest for members. See docs/reference/accounts.md § Limits on
sign-up.
"""

import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from api.limits import LimitReached

from .models import DailyTotal

logger = logging.getLogger(__name__)

SIGN_UPS = "sign_ups"
SIGN_UP_EMAILS = "sign_up_emails"


def _limit(kind):
    return settings.SIGN_UP_DAILY_LIMITS[kind]


def _until_tomorrow():
    now = timezone.now()
    tomorrow = datetime.combine(
        now.date() + timedelta(days=1), time.min, tzinfo=now.tzinfo
    )
    return (tomorrow - now).total_seconds()


def is_full(kind):
    return DailyTotal.objects.filter(
        kind=kind, day=timezone.now().date(), total__gte=_limit(kind)
    ).exists()


def add(kind, message):
    """Count one more today, or refuse with ``message``."""
    today = timezone.now().date()
    with transaction.atomic():
        # One row a kind, reused each day, and locked so the total is exact.
        row, _ = DailyTotal.objects.select_for_update().get_or_create(
            kind=kind, defaults={"day": today}
        )
        if row.day != today:
            row.day, row.total = today, 0
        if row.total >= _limit(kind):
            raise LimitReached(message, _until_tomorrow())
        row.total += 1
        row.save(update_fields=["day", "total"])
        reached = row.total == _limit(kind)
    if reached:
        _tell_maintainer(kind)


def refuse_if_full(kind, message):
    if is_full(kind):
        raise LimitReached(message, _until_tomorrow())


def _tell_maintainer(kind):
    """Once a day at most: only the one that reaches the limit gets here."""
    what = "sign-ups" if kind == SIGN_UPS else "sign-up emails"
    logger.warning("Today's limit of %s %s has been reached", _limit(kind), what)
    admins = get_user_model().objects.filter(is_superuser=True, is_active=True)
    try:
        send_mail(
            "TimeLine: sign-ups are full for today",
            f"Today's limit of {_limit(kind)} {what} has been reached, so nobody "
            "else can sign up until tomorrow (midnight UTC).\n\n"
            "If these look like real people, the limit can be raised: see "
            '"Limits on sign-up" in docs/reference/accounts.md.\n',
            None,
            [admin.email for admin in admins],
        )
    except Exception:  # an alert must never break the sign-up that set it off
        logger.exception("Could not email about today's sign-up limit")
