"""Taking content down in a way that can be undone, and keeping copies of it.

Hiding moves the text and photos out of the live row into ``KeptContent``, so no
feed, count, preview or saved photo address can still reach them. What's left is
what a delete would leave, except that its author is told. See
docs/reference/moderation.md.
"""

from datetime import timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.utils import timezone

from accounts.models import ModerationAction, User
from accounts.suspension import record_action

from .imaging import clear_avatar
from .models import (
    Comment,
    Event,
    EventPhoto,
    Group,
    KeptContent,
    KeptFile,
    Message,
    MessageAttachment,
    Notification,
    Post,
    PostImage,
    Report,
)

# 30 days to appeal and 7 to decide.
KEEP_FOR = timedelta(days=37)

Kind = KeptContent.Kind
MODELS = {
    Kind.POST: Post,
    Kind.COMMENT: Comment,
    Kind.MESSAGE: Message,
    Kind.EVENT_PHOTO: EventPhoto,
    Kind.PROFILE_PHOTO: User,
    Kind.BIO: User,
    Kind.GROUP_PHOTO: Group,
}
AUTHOR = {Kind.COMMENT: "author", Kind.POST: "author", Kind.MESSAGE: "sender",
          Kind.EVENT_PHOTO: "uploader", Kind.GROUP_PHOTO: "creator"}


class CannotHide(Exception):
    """Says why, for whoever ran the command."""


def notice(what):
    return (
        f"We removed this {what}. If you think that's a mistake, email "
        f"{settings.SUPPORT_EMAIL}."
    )


def find(kind, number, *, lock=False):
    rows = MODELS[kind].objects
    row = (rows.select_for_update() if lock else rows).filter(pk=number).first()
    if row is None:
        raise CannotHide(f"There's no {kind.label.lower()} {number}.")
    return row


def photos_of(kind, row):
    """``[(details, image, thumbnail)]`` for whatever photos ``row`` has."""

    def sizes(photo):
        return {"width": photo.width, "height": photo.height, "size": photo.size}

    if kind == Kind.POST:
        return [(sizes(p), p.image, p.thumbnail) for p in row.images.all()]
    if kind == Kind.MESSAGE:
        return [
            ({**sizes(p), "kind": p.kind}, p.file, p.thumbnail)
            for p in row.attachments.all()
        ]
    if kind == Kind.EVENT_PHOTO:
        details = {
            **sizes(row),
            "event": row.event_id,
            "created_at": row.created_at.isoformat(),
        }
        return [(details, row.image, row.thumbnail)]
    if kind in (Kind.PROFILE_PHOTO, Kind.GROUP_PHOTO) and row.avatar:
        return [({"size": row.avatar_size}, row.avatar, row.avatar_thumb)]
    return []


def _text(kind, row):
    if kind == Kind.BIO:
        return row.bio
    return getattr(row, "text", "")


def keep_copy(kind, row, *, reason, keep=False, hidden_at=None, leaving=False):
    """Copy ``row``'s text and photos into the store, leaving ``row`` alone.

    ``leaving`` means its author's account is going too, so can't be linked to.
    """
    author = getattr(row, AUTHOR[kind]) if kind in AUTHOR else row
    kept = KeptContent.objects.create(
        kind=kind,
        number=row.pk,
        user=None if leaving else author,
        user_number=author.pk if author else None,
        text=_text(kind, row),
        reason=reason,
        keep=keep,
        hidden_at=hidden_at,
    )
    for details, image, thumbnail in photos_of(kind, row):
        photo = KeptFile(content=kept, details=details)
        for name, source in (("image", image), ("thumbnail", thumbnail)):
            try:
                with source.open("rb") as handle:
                    data = handle.read()
            except (FileNotFoundError, ValueError):
                continue  # The row outlived its file, so there's nothing to keep.
            getattr(photo, name).save(source.name, ContentFile(data), save=False)
        photo.save()
    return kept


def can_hide(kind, number):
    row = MODELS[kind].objects.filter(pk=number).first()
    if row is None or getattr(row, "is_deleted", False) or getattr(
        row, "hidden_at", None
    ):
        return False
    return bool(_text(kind, row) or photos_of(kind, row))


@transaction.atomic
def hide(kind, number, *, reason, done_by, keep=False):
    row = find(kind, number, lock=True)
    if getattr(row, "is_deleted", False) or getattr(row, "hidden_at", None):
        raise CannotHide("That's already hidden or deleted.")
    if not (_text(kind, row) or photos_of(kind, row)):
        raise CannotHide("There's nothing there to hide.")
    now = timezone.now()
    kept = keep_copy(kind, row, reason=reason, keep=keep, hidden_at=now)

    if kind == Kind.POST:
        row.images.all().delete()
        row.text, row.hidden_at = "", now
        row.save(update_fields=["text", "hidden_at"])
        # Each one links to the post, or to a comment on it.
        Notification.objects.filter(Q(post=row) | Q(comment__post=row)).delete()
    elif kind in (Kind.COMMENT, Kind.MESSAGE):
        # Marked as deleted too, so everything that leaves out deleted ones does.
        row.text, row.hidden_at, row.deleted_at = "", now, now
        row.save(update_fields=["text", "hidden_at", "deleted_at"])
        row.reactions.all().delete()
        if kind == Kind.COMMENT:
            row.notifications.all().delete()
        else:
            row.attachments.all().delete()
    elif kind == Kind.EVENT_PHOTO:
        row.delete()
    elif kind == Kind.PROFILE_PHOTO:
        clear_avatar(row)
        row.save(update_fields=["avatar", "avatar_thumb", "avatar_size"])
    else:
        row.bio = ""
        row.save(update_fields=["bio"])

    record_action(
        ModerationAction.Kind.HIDDEN, kept.user, reason, done_by, about=str(kept)
    )
    return kept


def _put_back(photo, row, image="image"):
    """Give ``row`` its own copy of a kept photo, under a new address."""
    for source, target in ((photo.image, image), (photo.thumbnail, "thumbnail")):
        if source:
            with source.open("rb") as handle:
                getattr(row, target).save(
                    source.name, ContentFile(handle.read()), save=False
                )
    return row


@transaction.atomic
def restore(kind, number, *, reason, done_by):
    kept = (
        KeptContent.objects.select_for_update()
        .filter(kind=kind, number=number, hidden_at__isnull=False)
        .order_by("-hidden_at")
        .first()
    )
    if kept is None:
        raise CannotHide(f"No hidden {kind.label.lower()} {number}.")
    if kept.user is None:
        raise CannotHide("Its author has deleted their account.")
    photos = list(kept.files.all())

    if kind == Kind.EVENT_PHOTO:
        details = photos[0].details
        if not Event.objects.filter(pk=details["event"]).exists():
            raise CannotHide("That event has been deleted.")
        photo = EventPhoto(
            pk=number, event_id=details["event"], uploader=kept.user,
            **{k: details[k] for k in ("width", "height", "size")},
        )
        _put_back(photos[0], photo).save(force_insert=True)
        EventPhoto.objects.filter(pk=number).update(created_at=details["created_at"])
    else:
        row = MODELS[kind].objects.select_for_update().filter(pk=number).first()
        if kind in (Kind.PROFILE_PHOTO, Kind.BIO):
            if row.avatar if kind == Kind.PROFILE_PHOTO else row.bio:
                raise CannotHide("They've set a new one since.")
        elif row is None or not row.hidden_at:
            raise CannotHide("Its author has deleted it since.")

        if kind == Kind.PROFILE_PHOTO:
            for source, target in (
                (photos[0].image, row.avatar),
                (photos[0].thumbnail, row.avatar_thumb),
            ):
                with source.open("rb") as handle:
                    target.save(source.name, ContentFile(handle.read()), save=False)
            row.avatar_size = photos[0].details["size"]
            row.save(update_fields=["avatar", "avatar_thumb", "avatar_size"])
        elif kind == Kind.BIO:
            row.bio = kept.text
            row.save(update_fields=["bio"])
        else:
            row.text, row.hidden_at = kept.text, None
            fields = ["text", "hidden_at"]
            if kind != Kind.POST:
                row.deleted_at = None
                fields.append("deleted_at")
            row.save(update_fields=fields)
            for photo in photos:
                if kind == Kind.POST:
                    _put_back(photo, PostImage(post=row, **photo.details)).save()
                else:
                    new = MessageAttachment(message=row, **photo.details)
                    _put_back(photo, new, "file").save()

    record_action(
        ModerationAction.Kind.RESTORED, kept.user, reason, done_by, about=str(kept)
    )
    if kept.keep:
        kept.hidden_at = None
        kept.save(update_fields=["hidden_at"])
    else:
        kept.delete()


@transaction.atomic
def set_keep(kind, number, keep, *, reason, done_by):
    """Keep a copy whatever its author does, or stop keeping it."""
    copies = KeptContent.objects.filter(kind=kind, number=number)
    if keep and not copies.exists():
        kept = keep_copy(kind, find(kind, number), reason=reason, keep=True)
    else:
        kept = copies.first()
        if kept is None:
            raise CannotHide("There's no copy of that.")
        copies.update(keep=keep)
    record_action(
        ModerationAction.Kind.KEPT if keep else ModerationAction.Kind.NOT_KEPT,
        kept.user, reason, done_by,
        about=str(kept), user_number=kept.user_number,
    )


def _open_reports(kind, number):
    # A profile photo or bio is reported by reporting the person.
    if kind in (Kind.PROFILE_PHOTO, Kind.BIO):
        kind = Report.Kind.PERSON
    elif kind == Kind.GROUP_PHOTO:
        kind = Report.Kind.GROUP
    return Report.objects.filter(
        kind=kind, number=number, status=Report.Status.OPEN
    )


def keep_if_reported(row, *, leaving=False):
    """Call before a row's content goes, so an open report still has its subject.

    For a person or a group that's the photo. The report has the rest.
    """
    kind = next(k for k, model in MODELS.items() if model is type(row))
    if kind == Kind.EVENT_PHOTO and KeptContent.objects.filter(
        kind=kind, number=row.pk
    ).exists():
        return  # Hiding one deletes the row, and has just made a copy.
    if (_text(kind, row) or photos_of(kind, row)) and _open_reports(
        kind, row.pk
    ).exists():
        keep_copy(
            kind, row, reason="Deleted while a report was open.", leaving=leaving
        )


def _before_delete(sender, instance, origin=None, **kwargs):
    # ``origin`` is whatever ``.delete()`` was called on: a row or a queryset.
    started_from = getattr(origin, "model", type(origin))
    keep_if_reported(instance, leaving=started_from is User)


def register():
    """Connected in ``ApiConfig.ready``, so deletes that cascade are covered."""
    for model in (Post, Comment, Message, EventPhoto, User, Group):
        pre_delete.connect(
            _before_delete, sender=model, dispatch_uid=f"keep-reported:{model.__name__}"
        )


def forget(user):
    """The account is being deleted: drop copies nobody needs to look at."""
    for kept in KeptContent.objects.filter(user=user, keep=False):
        if not _open_reports(kept.kind, kept.number).exists():
            kept.delete()


def delete_old():
    """Delete copies past the time for appealing. Returns how many."""
    gone = 0
    for kept in KeptContent.objects.filter(
        keep=False, created_at__lt=timezone.now() - KEEP_FOR
    ):
        if not _open_reports(kept.kind, kept.number).exists():
            kept.delete()
            gone += 1
    return gone


def removed_from(user):
    """What we've taken from ``user`` that has no place of its own to say so."""
    return [
        {
            "id": kept.pk,
            "text": notice(kept.get_kind_display().lower()),
            "removed_at": kept.hidden_at,
        }
        for kept in KeptContent.objects.filter(
            user=user,
            kind__in=(Kind.EVENT_PHOTO, Kind.PROFILE_PHOTO, Kind.BIO),
            hidden_at__isnull=False,
        ).order_by("-hidden_at")
    ]
