"""Show one report in full: ``show_report 12``."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.models import ModerationAction
from api.models import ContentKind, GroupMembership, Report
from api.reports import photo_files


class Command(BaseCommand):
    help = "Show what was reported, who by, and what's happened before."

    def add_arguments(self, parser):
        parser.add_argument("number", type=int)

    def handle(self, *args, number, **options):
        report = Report.objects.filter(pk=number).first()
        if report is None:
            raise CommandError(f"There's no report {number}.")

        def show(label, value):
            self.stdout.write(f"{label + ':':<15}{value}")

        show("Report", f"{report.pk} ({report.get_status_display().lower()})")
        show("Made", f"{report.created_at:%d %b %Y, %H:%M} UTC")
        show("About", report.target_label())
        show("Why", report.category_label() + (" (URGENT)" if report.is_urgent else ""))
        show("They wrote", report.reason or "nothing")
        reporter = report.reporter
        show("Made by", self.name(reporter) if reporter else "a deleted account")
        if report.closed_at:
            show("Closed", f"{report.closed_at:%d %b %Y} by {report.closed_by}")
            show("Note", report.closing_note)

        person, account = report.reported_user_number, None
        if person:
            account = get_user_model().objects.filter(pk=person).first()
            show("Account", self.name(account) if account else f"{person} (deleted)")
            others = Report.objects.filter(reported_user_number=person).exclude(
                pk=report.pk
            )
            show("Other reports", ", ".join(str(r.pk) for r in others) or "none")
            for action in ModerationAction.objects.filter(user_number=person):
                show(
                    "Before",
                    f"{action.created_at:%d %b %Y} {action.get_kind_display()} "
                    f"{action.about}: {action.reason}",
                )
        elif report.kind == Report.Kind.GROUP:
            for admin in GroupMembership.objects.filter(
                group_id=report.number,
                role=GroupMembership.Role.ADMIN,
                status=GroupMembership.Status.ACTIVE,
            ).select_related("user"):
                show("Group admin", self.name(admin.user))

        self.stdout.write("\nWhat was reported:")
        self.stdout.write(report.reported_text or "(no text)")
        for name in photo_files(report):
            self.stdout.write(f"Photo: {name}")

        if not report.is_open:
            return
        self.stdout.write("\nWhat you can do:")
        hideable = []
        if report.kind in ContentKind.values:
            hideable = [report.kind]
        elif report.kind == Report.Kind.PERSON and account:
            if account.avatar:
                hideable.append(ContentKind.PROFILE_PHOTO.value)
            if account.bio:
                hideable.append(ContentKind.BIO.value)
        for kind in hideable:
            self.stdout.write(f"  hide_content {kind} {report.number}")
        if account and not account.suspended_at:
            self.stdout.write(f"  suspend_user {person}")
        self.stdout.write(f"  resolve_report {report.pk} --acted, or --no-action")

    def name(self, user):
        suspended = ", suspended" if user.suspended_at else ""
        return f"{user.display_name} (account {user.pk}{suspended})"
