from django.core.management.base import BaseCommand

from trade.updates import announce_update


class Command(BaseCommand):
    help = "يبعت رسالة تليجرام بالتعديلات الجديدة في السيستم (بيتشغل لوحده بعد migrate). --force = ابعت آخر تحديث تاني"

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true")

    def handle(self, *args, **opts):
        text = announce_update(force=opts["force"])
        self.stdout.write(text or "مفيش تحديث جديد")
