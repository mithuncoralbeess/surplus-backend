import logging
from django.core.management.base import BaseCommand
from AdminApp.services import EmailService

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Dispatches the monthly Surplus Insider newsletter with the latest 4 unsent blogs "
        "to all CONTACTED (non-blocked) newsletter subscribers. Safe to re-run: never sends "
        "duplicate blogs or duplicate monthly issues to a subscriber."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--email",
            type=str,
            help="Send only to a specific Contacted subscriber email.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview eligible subscribers and selected unsent blogs without sending or logging.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Bypass same-month duplicate check (still excludes previously sent blog IDs).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of subscribers to process.",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=0.4,
            help="Seconds to pause between sends (default: 0.4).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        summary = EmailService.send_monthly_newsletter_batch(
            email_filter=options.get("email"),
            dry_run=dry_run,
            limit=options.get("limit"),
            delay=options.get("delay", 0.4),
            force=options.get("force", False),
        )

        self.stdout.write(
            self.style.NOTICE(
                f"=== The Surplus Insider Issue {summary['issue_number']} ({summary['issue_month_label']}) ==="
            )
        )
        self.stdout.write(f"Eligible CONTACTED subscribers: {summary['total_eligible']}")

        for item in summary["results"]:
            status = item.get("status")
            if status in ("sent", "dry_run"):
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  [{status.upper()}] {item['email']} -> blogs {item.get('blog_ids')}"
                    )
                )
            elif status in ("already_sent_this_month", "no_unsent_blogs"):
                self.stdout.write(f"  [SKIP] {item['email']} -> {item.get('message')}")
            else:
                self.stdout.write(self.style.ERROR(f"  [FAIL] {item['email']} -> {item.get('message')}"))

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. sent={summary['sent_count']}, dry_run={summary['dry_run_count']}, "
                f"skipped_month={summary['skipped_already_sent']}, "
                f"skipped_no_blogs={summary['skipped_no_blogs']}, failed={summary['failed_count']}"
            )
        )
