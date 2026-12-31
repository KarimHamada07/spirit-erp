from django.core.management.base import BaseCommand

from trade.treasury import cheque_alerts


class Command(BaseCommand):
    help = "تنبيه تليجرام بالشيكات اللي ميعادها خلال 5 أيام (بيتشغل لوحده مع nightly)"

    def handle(self, *args, **opts):
        self.stdout.write(f"اتبعت تنبيه لـ {cheque_alerts()} شيك")
