from django.core.management.base import BaseCommand, CommandError

from AdminApp.buyer_alerts import notify_buyers_for_item
from AdminApp.models import Lot, Product


class Command(BaseCommand):
    help = "Dry-run or dispatch buyer match alerts for a Product or Lot without sending unless --send is passed."

    def add_arguments(self, parser):
        parser.add_argument("--product", type=int, help="Product primary key ID")
        parser.add_argument("--lot", type=int, help="Lot primary key ID")
        parser.add_argument("--threshold", type=int, default=60, help="Minimum match score (0-100)")
        parser.add_argument("--send", action="store_true", help="Actually dispatch notifications (default is dry-run)")
        parser.add_argument("--force", action="store_true", help="Bypass duplicate/frequency/approval gates")

    def handle(self, *args, **options):
        prod_id = options.get("product")
        lot_id = options.get("lot")
        threshold = options.get("threshold", 60)
        dry_run = not bool(options.get("send"))
        force = bool(options.get("force"))

        if not prod_id and not lot_id:
            raise CommandError("Provide either --product <id> or --lot <id>.")

        if prod_id:
            item = Product.objects.select_related("category", "subcategory").filter(id=prod_id).first()
            label = f"Product #{prod_id}"
        else:
            item = Lot.objects.filter(id=lot_id).first()
            label = f"Lot #{lot_id}"

        if not item:
            raise CommandError(f"{label} not found.")

        result = notify_buyers_for_item(item, threshold=threshold, dry_run=dry_run, force=force)
        mode_tag = "DRY RUN" if dry_run else "LIVE SEND"
        self.stdout.write(
            f"[{mode_tag}] {label} ('{result.get('title')}') -> matched={result.get('matched_count')}, notified={result.get('notified_count')}"
        )
        if result.get("skipped_reason"):
            self.stdout.write(self.style.WARNING(f"Skipped: {result['skipped_reason']}"))
        for r in result.get("recipients", []):
            status_txt = "SEND" if r["allowed"] else f"SKIP ({r['skip_reason']})"
            self.stdout.write(
                f"  - sub#{r['subscriber_id']} {r['name']} ({r['email'] or r['phone']}): score={r['score']} [{', '.join(r['reasons'])}] -> {status_txt}"
            )
