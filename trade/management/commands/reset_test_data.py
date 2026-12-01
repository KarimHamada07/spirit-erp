"""مسح بيانات التجربة قبل التشغيل الحقيقي، مع الإبقاء على المستخدمين وصلاحياتهم (التفاصيل في trade/reset.py).

    python manage.py reset_test_data                        # بيقولك هيمسح كام سجل من غير ما يمسح
    python manage.py reset_test_data --yes                  # يمسح (بعد نسخة احتياطية)
    python manage.py reset_test_data --yes --keep-parties   # والعملاء والموردين يفضلوا

نفس الحاجة من السيستم: "مسح بيانات التجربة" (للأدمن بس).
"""
from django.core.management.base import BaseCommand, CommandError

from trade.reset import ResetError, preview, reset_data


class Command(BaseCommand):
    help = "يمسح بيانات التجربة (فواتير، أصناف، خزنة...) ويسيب المستخدمين وصلاحياتهم والإعدادات"

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true", help="تأكيد المسح (من غيره الأمر مش هيعمل حاجة)")
        parser.add_argument("--keep-parties", action="store_true", help="سيب العملاء والموردين")
        parser.add_argument("--no-backup", action="store_true", help="من غير نسخة احتياطية قبل المسح (مش منصوح بيه)")

    def handle(self, *args, **opts):
        rows = preview(opts["keep_parties"])
        self.stdout.write(f"هيتمسح {sum(n for _, n in rows)} سجل من {len(rows)} جدول.")
        if not opts["yes"]:
            raise CommandError("ماحصلش حاجة. عشان تمسح فعلاً شغّل الأمر تاني ومعاه --yes")
        try:
            total, gone, path = reset_data(opts["keep_parties"], backup=not opts["no_backup"])
        except ResetError as e:
            raise CommandError(str(e))
        if path:
            self.stdout.write(self.style.SUCCESS(f"النسخة الاحتياطية: {path}"))
        kept = "، والعملاء والموردين" if opts["keep_parties"] else ""
        self.stdout.write(self.style.SUCCESS(
            f"تم: اتمسح {total} سجل و{gone} ملف. المستخدمين والصلاحيات والإعدادات{kept} زي ما هما."))
