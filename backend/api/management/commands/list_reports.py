"""List reports: ``list_reports``, or ``list_reports --all`` for closed ones too."""

from django.core.management.base import BaseCommand
from django.utils import timezone

from api.models import Report


class Command(BaseCommand):
    help = "List open reports, urgent ones first, then the oldest."

    def add_arguments(self, parser):
        parser.add_argument("--all", action="store_true", help="Closed ones too.")

    def handle(self, *args, **options):
        reports = Report.objects.all()
        if not options["all"]:
            reports = reports.filter(status=Report.Status.OPEN)
        reports = sorted(
            reports, key=lambda r: (not r.is_open, not r.is_urgent, r.created_at)
        )
        for r in reports:
            hours = int((timezone.now() - r.created_at).total_seconds() // 3600)
            age = f"{hours}h ago" if hours < 48 else f"{hours // 24}d ago"
            person = r.reported_user_number
            self.stdout.write(
                "  ".join(
                    [
                        f"{r.pk:>5}",
                        "URGENT" if r.is_urgent else "      ",
                        f"{r.target_label():<22}",
                        f"{r.category_label():<30}",
                        f"{'account ' + str(person) if person else '':<14}",
                        f"{age:<9}",
                        "" if r.is_open else r.get_status_display(),
                    ]
                ).rstrip()
            )
        self.stdout.write(f"{len(reports)} report{'' if len(reports) == 1 else 's'}.")
