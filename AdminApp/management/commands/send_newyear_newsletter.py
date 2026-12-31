from django.core.management.base import BaseCommand
from django.template.loader import render_to_string

from AdminApp.services import EmailService


class Command(BaseCommand):
    help = "Send the Happy New Year newsletter email template to a specified recipient (e.g. for testing)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--email",
            type=str,
            required=True,
            help="Recipient email address (e.g. mithunraj1590@gmail.com).",
        )
        parser.add_argument(
            "--name",
            type=str,
            default="",
            help="Optional recipient name for personalized greeting.",
        )
        parser.add_argument(
            "--year",
            type=int,
            default=2027,
            help="Target New Year (default: 2027).",
        )
        parser.add_argument(
            "--subject",
            type=str,
            default=None,
            help="Optional custom email subject line.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Render the template and report details without sending.",
        )

    def handle(self, *args, **options):
        email = options["email"].strip()
        name = options.get("name", "").strip()
        year = options.get("year", 2027)
        subject = options.get("subject")
        dry_run = options.get("dry_run", False)

        ctx = EmailService.get_newyear_newsletter_context(
            to_email=email,
            subject=subject,
            recipient_name=name,
            year=year,
        )

        if dry_run:
            html = render_to_string("emails/newyear_2027_newsletter.html", ctx)
            self.stdout.write(
                self.style.SUCCESS(
                    f"[DRY RUN] Would send '{ctx['subject']}' to {email} ({len(html)} bytes rendered)."
                )
            )
            return

        ok = EmailService.send_newyear_newsletter_email(
            to_email=email,
            subject=subject,
            recipient_name=name,
            year=year,
        )
        if ok:
            self.stdout.write(self.style.SUCCESS(f"New Year {year} newsletter sent to {email}."))
        else:
            self.stderr.write(self.style.ERROR(f"Failed to send New Year {year} newsletter to {email}."))
