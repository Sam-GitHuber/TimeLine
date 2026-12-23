"""Handling reports: telling us about them, and closing them.

A report is made by ``ReportCreateView``. See docs/reference/moderation.md.
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import hiding
from .models import ContentKind, Group, KeptContent, Notification, Report

# The least time between two emails. Everything that arrives in between goes in the
# next one, so a flood of reports can't use up the day's emails or be missed.
URGENT_EVERY = timedelta(hours=1)
OTHERS_EVERY = timedelta(hours=6)
MOST_LISTED = 30


class CannotClose(Exception):
    """Says why, for whoever ran the command."""


def email_new():
    """Email us about reports we haven't been told about.

    Run every minute by ``send_pushes --loop``. If sending fails they stay
    unmarked, so the next run tries again.
    """
    waiting = Report.objects.filter(
        status=Report.Status.OPEN, emailed_at__isnull=True
    ).order_by("id")
    urgent = {"category__in": Report.URGENT}
    for subject, new, sent, every in (
        (
            "TimeLine: urgent report",
            waiting.filter(**urgent),
            Report.objects.filter(**urgent),
            URGENT_EVERY,
        ),
        (
            "TimeLine: new report",
            waiting.exclude(**urgent),
            Report.objects.exclude(**urgent),
            OTHERS_EVERY,
        ),
    ):
        reports = list(new)
        last = sent.aggregate(last=Max("emailed_at"))["last"]
        if not reports or (last and timezone.now() - last < every):
            continue
        _send(subject, reports)
        Report.objects.filter(pk__in=[r.pk for r in reports]).update(
            emailed_at=timezone.now()
        )


def _send(subject, reports):
    # Never what was reported, who by, or what they wrote: email isn't private.
    lines = [
        f"Report {r.pk}: {r.get_kind_display().lower()}, {r.category_label().lower()}"
        for r in reports[:MOST_LISTED]
    ]
    if len(reports) > MOST_LISTED:
        lines.append(f"and {len(reports) - MOST_LISTED} more")
    admins = get_user_model().objects.filter(is_superuser=True, is_active=True)
    send_mail(
        subject,
        "\n".join(lines)
        + "\n\nRead one with show_report, on the server. See "
        '"Handling reports" in docs/deploy.md.\n',
        None,
        [admin.email for admin in admins] or [settings.SUPPORT_EMAIL],
    )


@transaction.atomic
def close(numbers, *, acted, note, done_by):
    """Close reports and tell whoever made them. All of them, or none."""
    reports = list(
        Report.objects.select_for_update().filter(pk__in=numbers).order_by("id")
    )
    missing = set(numbers) - {r.pk for r in reports}
    if missing:
        raise CannotClose(f"There's no report {min(missing)}.")
    for report in reports:
        if report.status != Report.Status.OPEN:
            raise CannotClose(f"Report {report.pk} is already closed.")
        report.status = (
            Report.Status.RESOLVED if acted else Report.Status.DISMISSED
        )
        report.closed_at = timezone.now()
        report.closed_by = done_by
        report.closing_note = note
        report.save(
            update_fields=["status", "closed_at", "closed_by", "closing_note"]
        )
        if report.reporter_id:
            # Not through ``create_notification``, which would also send a push.
            # Someone else might see the lock screen.
            Notification.objects.create(
                recipient_id=report.reporter_id,
                kind=Notification.Kind.REPORT_ANSWERED,
                report=report,
            )
    return reports


def outcome_text(report):
    kind = report.get_kind_display().lower()
    about = f"{'an' if kind[0] in 'aeiou' else 'a'} {kind}"
    if report.status == Report.Status.RESOLVED:
        return f"We looked into your report about {about} and took action."
    return (
        f"We looked into your report about {about} and didn't take action. "
        f"If you think we got it wrong, email {settings.SUPPORT_EMAIL}."
    )


def photo_files(report):
    """Where the photos it's about are, live or kept, relative to the media folder."""
    if report.kind == Report.Kind.GROUP:
        group = Group.objects.filter(pk=report.number).first()
        return [group.avatar.name] if group and group.avatar else []
    kind = report.kind
    if kind == Report.Kind.PERSON:
        kind = ContentKind.PROFILE_PHOTO
    if kind not in hiding.MODELS:
        return []
    kind = ContentKind(kind)
    row = hiding.MODELS[kind].objects.filter(pk=report.number).first()
    live = [image.name for _, image, _ in hiding.photos_of(kind, row)] if row else []
    kept = [
        photo.image.name
        for copy in KeptContent.objects.filter(kind=kind, number=report.number)
        for photo in copy.files.all()
    ]
    return live + kept
