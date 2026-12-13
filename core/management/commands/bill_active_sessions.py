from django.core.management.base import BaseCommand

from core import services


class Command(BaseCommand):
    help = "Bill every in-progress session (safe to run repeatedly, e.g. from cron every minute)."

    def handle(self, *args, **options):
        n = services.bill_all_active()
        self.stdout.write(f"Billed {n} active session(s).")
