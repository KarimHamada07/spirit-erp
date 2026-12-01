"""مسح بيانات التجربة قبل التشغيل الحقيقي، مع الإبقاء على المستخدمين وصلاحياتهم.

    python manage.py reset_test_data --yes                  # يمسح كل حاجة اتدخلت (ومعاها العملاء والموردين)
    python manage.py reset_test_data --yes --keep-parties   # نفس الكلام بس العملاء والموردين يفضلوا

قبل المسح بياخد نسخة احتياطية لوحده (backup_db)، فلو حاجة اتمسحت غلط ترجع منها.

بيفضل (إعدادات مش بيانات):
  المستخدمين والمجموعات والصلاحيات، ملفات الموظفين (المرتب/المدير/مكان البصمة/رصيد الإجازات)،
  أماكن الشغل، الخزن والعهد (من غير حركات)، المخازن (من غير أرصدة)، البياعين ونسب العمولة،
  إعدادات المتجر ومصاريف الشحن وسلايدر الصفحة الرئيسية.
بيتمسح:
  الأصناف والمقاسات وصورها، فواتير البيع والتوريد والمرتجعات، الدفعات وحركات الخزنة والتحويلات، المصروفات،
  العهد وتصفياتها، الأونلاين وطلبات الموقع، الجرد وأذون الصرف، الخامات والإنتاج، البصمة والمأموريات والإجازات
  وحساب الموظفين، متابعة التحصيل، سجل النشاط والمراجعة. والترقيم بيبدأ من 1 تاني.
"""
from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import FileField, ProtectedError, RestrictedError

from trade.notify import muted

# الإعدادات اللي بتفضل
KEEP = {"CashBox", "Seller", "CommissionRate", "Workplace", "EmployeeProfile", "ShippingZone", "StoreSettings",
        "HeroSlide", "Warehouse"}
PARTIES = {"Customer", "Supplier"}


def _files_of(model):
    """أسماء الملفات المرفوعة لصفوف الموديل (عشان تتمسح من على السيرفر بعد ما الصفوف تتمسح)"""
    fields = [f for f in model._meta.fields if isinstance(f, FileField)]
    out = []
    for f in fields:
        for name in model._base_manager.exclude(**{f.name: ""}).values_list(f.name, flat=True):
            if name:
                out.append((f.storage, name))
    return out


class Command(BaseCommand):
    help = "يمسح بيانات التجربة (فواتير، أصناف، خزنة...) ويسيب المستخدمين وصلاحياتهم والإعدادات"

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true", help="تأكيد المسح (من غيره الأمر مش هيعمل حاجة)")
        parser.add_argument("--keep-parties", action="store_true", help="سيب العملاء والموردين")
        parser.add_argument("--no-backup", action="store_true", help="من غير نسخة احتياطية قبل المسح (مش منصوح بيه)")

    def handle(self, *args, **opts):
        keep = KEEP | (PARTIES if opts["keep_parties"] else set())
        models = [m for m in apps.get_app_config("trade").get_models() if m.__name__ not in keep]
        counts = {m: m._base_manager.count() for m in models}
        total = sum(counts.values())
        self.stdout.write(f"هيتمسح {total} سجل من {sum(1 for c in counts.values() if c)} جدول.")
        if not opts["yes"]:
            raise CommandError("ماحصلش حاجة. عشان تمسح فعلاً شغّل الأمر تاني ومعاه --yes")

        if not opts["no_backup"]:
            from trade.management.commands.backup_db import default_dir, make_backup
            path = make_backup(default_dir(), keep=30)
            self.stdout.write(self.style.SUCCESS(f"النسخة الاحتياطية: {path}"))

        files = [x for m in models for x in _files_of(m)]
        with muted(), transaction.atomic():
            # بنمسح ونعيد لحد ما كله يتمسح (الجداول المحمية بتتمسح بعد اللي بيشاور عليها)
            left = [m for m in models if counts[m]]
            for _ in range(len(left) + 2):
                still = []
                for m in left:
                    try:
                        m._base_manager.all().delete()
                    except (ProtectedError, RestrictedError):
                        still.append(m)
                left = [m for m in still if m._base_manager.exists()]
                if not left:
                    break
            if left:
                raise CommandError("مقدرتش أمسح: " + "، ".join(m.__name__ for m in left))
            # المسح نفسه بيسجل في سجل المراجعة والنشاط، فبنفضّيهم في الآخر
            for name in ("AuditLog", "ActivityLog"):
                if name not in keep:
                    apps.get_model("trade", name)._base_manager.all().delete()
            with connection.cursor() as cur:
                cur.execute("DELETE FROM django_admin_log")
                if connection.vendor == "sqlite":           # الترقيم يبدأ من 1 تاني (فاتورة #1 ...)
                    tables = [m._meta.db_table for m in models] + ["django_admin_log"]
                    cur.execute("SELECT name FROM sqlite_master WHERE name='sqlite_sequence'")
                    if cur.fetchone():
                        cur.execute(f"DELETE FROM sqlite_sequence WHERE name IN ({','.join(['%s'] * len(tables))})",
                                    tables)

        gone = 0
        for storage, name in files:
            try:
                if storage.exists(name):
                    storage.delete(name)
                    gone += 1
            except Exception:                               # ملف مش موجود أو مقفول: مش مشكلة
                pass

        from trade.treasury import ensure_defaults
        ensure_defaults()
        kept = "، والعملاء والموردين" if opts["keep_parties"] else ""
        self.stdout.write(self.style.SUCCESS(
            f"تم: اتمسح {total} سجل و{gone} ملف. المستخدمين والصلاحيات والإعدادات{kept} زي ما هما."))
