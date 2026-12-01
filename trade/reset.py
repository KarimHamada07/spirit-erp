"""مسح بيانات التجربة مع الإبقاء على المستخدمين وصلاحياتهم والإعدادات.

بيستخدمه أمر `reset_test_data` وصفحة "مسح بيانات التجربة" (`reset_views`، للأدمن بس).

بيفضل (إعدادات مش بيانات): المستخدمين والمجموعات والصلاحيات، ملفات الموظفين، أماكن الشغل، الخزن والعهد
(من غير حركات)، المخازن (من غير أرصدة)، البياعين ونسب العمولة، إعدادات المتجر ومصاريف الشحن والسلايدر.
وكل الباقي بيتمسح (والعملاء والموردين كمان إلا لو keep_parties)، والترقيم بيبدأ من 1 تاني.
"""
from django.apps import apps
from django.db import connection, transaction
from django.db.models import FileField, ProtectedError, RestrictedError

from .notify import muted

KEEP = {"CashBox", "Seller", "CommissionRate", "Workplace", "EmployeeProfile", "ShippingZone", "StoreSettings",
        "HeroSlide", "Warehouse"}
PARTIES = {"Customer", "Supplier"}


class ResetError(Exception):
    pass


def _models(keep_parties):
    keep = KEEP | (PARTIES if keep_parties else set())
    return [m for m in apps.get_app_config("trade").get_models() if m.__name__ not in keep]


def preview(keep_parties=False):
    """[(اسم الجدول بالعربي، العدد)] للجداول اللي فيها بيانات هتتمسح"""
    rows = [(str(m._meta.verbose_name_plural), m._base_manager.count()) for m in _models(keep_parties)]
    return sorted([r for r in rows if r[1]], key=lambda r: -r[1])


def _files_of(model):
    out = []
    for f in model._meta.fields:
        if isinstance(f, FileField):
            for name in model._base_manager.exclude(**{f.name: ""}).values_list(f.name, flat=True):
                if name:
                    out.append((f.storage, name))
    return out


def reset_data(keep_parties=False, backup=True):
    """بيمسح ويرجّع (عدد السجلات، عدد الملفات، مسار النسخة الاحتياطية أو None)"""
    models = _models(keep_parties)
    counts = {m: m._base_manager.count() for m in models}
    backup_path = None
    if backup:
        from .management.commands.backup_db import default_dir, make_backup
        backup_path = make_backup(default_dir(), keep=30)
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
            raise ResetError("مقدرتش أمسح: " + "، ".join(m.__name__ for m in left))
        # المسح نفسه بيسجل في سجل المراجعة والنشاط، فبنفضّيهم في الآخر
        for name in ("AuditLog", "ActivityLog"):
            apps.get_model("trade", name)._base_manager.all().delete()
        with connection.cursor() as cur:
            cur.execute("DELETE FROM django_admin_log")
            if connection.vendor == "sqlite":               # الترقيم يبدأ من 1 تاني (فاتورة #1 ...)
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
        except Exception:                                   # ملف مش موجود أو مقفول: مش مشكلة
            pass
    from .treasury import ensure_defaults
    ensure_defaults()
    return sum(counts.values()), gone, backup_path
