"""How much one person can do: posts, photos, messages and so on.

The numbers are ``USAGE_LIMITS`` and friends in settings. They're set so that
ordinary use never meets them, and are lower for an account's first week.
See docs/reference/accounts.md § Usage limits.
"""

import logging
import shutil
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError

from .imaging import process_avatar
from .models import (
    Connection,
    EventPhoto,
    Group,
    MessageAttachment,
    PostImage,
    UsageCounter,
)

logger = logging.getLogger(__name__)

NEW_ACCOUNT_PERIOD = timedelta(days=7)


class LimitReached(APIException):
    """A 429 whose message is written for the person reading it. DRF turns
    ``wait`` into a ``Retry-After`` header."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_code = "limit_reached"

    def __init__(self, detail, wait):
        super().__init__(detail)
        self.wait = wait


class UploadsPaused(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Photos can't be added right now. Please try again later."
    default_code = "uploads_paused"


def _allowed(user, limit):
    is_new = timezone.now() - user.date_joined < NEW_ACCOUNT_PERIOD
    return limit["new" if is_new else "established"]


def _in_words(seconds):
    if seconds <= 90:
        return "in a minute"
    if seconds <= 90 * 60:
        return f"in about {round(seconds / 60)} minutes"
    return f"in about {round(seconds / 3600)} hours"


def spend(user, kind, amount=1):
    """Count ``amount`` of ``kind`` against ``user``, or raise ``LimitReached``.

    Counted in the database rather than with DRF's throttles, which count
    requests: ten photos in one post have to count as ten. The count starts at
    the first use and resets a fixed time later. Something refused isn't counted; something later deleted still is.
    """
    limit = settings.USAGE_LIMITS[kind]
    allowed = _allowed(user, limit)
    now = timezone.now()
    with transaction.atomic():
        # Locked, so simultaneous requests can't both take the last one.
        counter, _ = UsageCounter.objects.select_for_update().get_or_create(
            user=user, kind=kind, defaults={"resets_at": now + limit["per"]}
        )
        if counter.resets_at <= now:
            counter.used = 0
            counter.resets_at = now + limit["per"]
        left = max(allowed - counter.used, 0)
        if amount > left:
            wait = (counter.resets_at - now).total_seconds()
            if left:
                # Only photos are ever counted more than one at a time.
                photos = "photo" if left == 1 else "photos"
                message = f"You can only add {left} more {photos} for now."
            else:
                message = f"You've reached the limit for {limit['label']}."
            raise LimitReached(f"{message} Try again {_in_words(wait)}.", wait)
        counter.used += amount
        counter.save(update_fields=["used", "resets_at"])


def check_waiting_requests(user):
    """Refuse another connection request while too many are unanswered."""
    waiting = Connection.objects.filter(
        requester=user, status=Connection.Status.PENDING, requestee__is_active=True
    ).count()
    if waiting >= _allowed(user, settings.WAITING_REQUESTS_LIMIT):
        raise ValidationError(
            {
                "detail": (
                    f"You have {waiting} requests waiting for an answer. "
                    "Cancel one before sending another."
                )
            }
        )


def start_photos(user, count):
    """Call before processing ``count`` uploaded photos of any sort."""
    if _disk_is_full():
        logger.error("Photo upload refused: the media disk is nearly full")
        raise UploadsPaused()
    spend(user, "photos", count)


def _disk_is_full():
    """Photos share a disk with the database, which must always have room."""
    if settings.MEDIA_DISK_MAX_PERCENT >= 100:
        return False
    try:
        disk = shutil.disk_usage(settings.MEDIA_ROOT)
    except FileNotFoundError:
        # Nothing has ever been uploaded here, or media is stored elsewhere.
        return False
    # Out of what's usable, as `df` does: some of the total is reserved for root.
    return disk.used * 100 >= settings.MEDIA_DISK_MAX_PERCENT * (
        disk.used + disk.free
    )


def storage_used(user):
    """Bytes of photos this person is storing. A group's picture counts towards
    whoever created the group."""

    def total(rows, field="size"):
        return rows.aggregate(total=Sum(field))["total"] or 0

    return (
        user.avatar_size
        + total(PostImage.objects.filter(post__author=user))
        + total(EventPhoto.objects.filter(uploader=user))
        + total(MessageAttachment.objects.filter(message__sender=user))
        + total(Group.objects.filter(creator=user), "avatar_size")
    )


def check_storage(user, new_bytes):
    """Refuse photos that would take ``user`` over their total."""
    if storage_used(user) + new_bytes > _allowed(user, settings.PHOTO_STORAGE_LIMIT):
        raise ValidationError(
            {
                "detail": (
                    "You've used all your photo space. "
                    "Delete some photos to add more."
                )
            }
        )


def accept_avatar(user, upload):
    """``process_avatar`` for a picture ``user`` is uploading, within limits."""
    start_photos(user, 1)
    processed = process_avatar(upload)
    check_storage(user, processed["size"])
    return processed
