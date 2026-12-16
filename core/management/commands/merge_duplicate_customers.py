from django.core.management.base import BaseCommand
from core.services.phone_cleanup_service import normalize_and_merge_duplicate_customers


class Command(BaseCommand):
    help = "Normalizes all Customer phone & WhatsApp numbers to 10 digits and merges duplicates."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview duplicate counts and normalization stats without modifying the database.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        mode_label = "DRY RUN" if dry_run else "LIVE MERGE"
        self.stdout.write(f"[{mode_label}] Scanning Customer records...")

        stats = normalize_and_merge_duplicate_customers(dry_run=dry_run)
        self.stdout.write(
            self.style.SUCCESS(
                f"[{mode_label}] Scanned: {stats['total_scanned']} | "
                f"Duplicate Groups: {stats['duplicate_groups']} | "
                f"Duplicates Merged/Removed: {stats['duplicates_merged']} | "
                f"Phones Normalized: {stats['phones_normalized']} | "
                f"WhatsApp Normalized: {stats['whatsapp_normalized']}"
            )
        )
