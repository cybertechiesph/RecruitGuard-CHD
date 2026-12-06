from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from recruitment.services import describe_application, end_of_local_day, erase_expired_records


class Command(BaseCommand):
    help = (
        "Erase the personal details and files of applications closed longer ago than the "
        "keeping period (RECORD_RETENTION_YEARS, default 3 years), and of drafts never sent "
        "that have not changed for that long. A short record without the name is kept. Run "
        "daily. Run it with --dry-run first: erasing cannot be undone."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be erased, by application number, without changing anything.",
        )
        parser.add_argument(
            "--as-of",
            metavar="YYYY-MM-DD",
            help="With --dry-run only: preview as if today were this date.",
        )

    def handle(self, *args, **options):
        now = None
        if options["as_of"]:
            if not options["dry_run"]:
                raise CommandError(
                    "--as-of only works with --dry-run: a real clean-up always uses today's date."
                )
            try:
                now = end_of_local_day(date.fromisoformat(options["as_of"]))
            except ValueError as exc:
                raise CommandError("--as-of must be a date written as YYYY-MM-DD.") from exc

        result = erase_expired_records(now, dry_run=options["dry_run"])
        self.stdout.write(
            f"Keeping period: {result.years} year{'' if result.years == 1 else 's'}. "
            f"Applications closed on or before "
            f"{timezone.localtime(result.cutoff):%Y-%m-%d %H:%M} are due."
        )
        counts = result.counts
        if result.dry_run:
            for application in result.applications:
                self.stdout.write(f"would erase {describe_application(application)}")
            self.stdout.write(
                self.style.SUCCESS(
                    f"{counts['applications']} application(s) would be erased: "
                    f"{counts['files']} stored file(s) removed, "
                    f"{counts['accounts']} applicant sign-in(s) cleared."
                )
            )
            return
        self.stdout.write(
            self.style.SUCCESS(
                f"Erased {counts['applications']} application(s): "
                f"{counts['files']} stored file(s) removed, "
                f"{counts['notes']} note(s) emptied, "
                f"{counts['emails']} email(s) cleared, "
                f"{counts['accounts']} applicant sign-in(s) cleared, "
                f"{len(result.archives)} audit archive(s) updated."
            )
        )
