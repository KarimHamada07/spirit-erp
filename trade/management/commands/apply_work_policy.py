"""تطبيق لائحة الشغل على ملفات الموظفين الموجودة: الوردية من 3 العصر لـ 12 بالليل، سماح ربع ساعة، الأوفر تايم بساعتين،
4 أيام إجازة في الشهر من غير إجازة أسبوعية ثابتة، والمرتبات والوظايف من الهيكل الوظيفي (بالاسم).
من غير --yes بيعرض بس هيعمل إيه."""
from datetime import time
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db.models import Q

from trade.models import EmployeeProfile

# الاسم في السيستم (أي واحد من دول في الاسم أو اليوزر) ← الوظيفة والمرتب
STRUCTURE = [
    (("عمرو", "amr", "amro"), "مسؤول المخزن", Decimal("10000")),
    (("فلكس", "flex"), "مسؤول المبيعات", Decimal("8000")),
    (("اورا", "أورا", "aura"), "مسؤول التسويق", Decimal("8000")),
    (("كريم", "karim", "kareem"), "مسؤول الحسابات", Decimal("10000")),
    (("يوسف", "youssef", "yousef", "yusuf"), "أمين مخزن", Decimal("6000")),
    (("هشام", "hesham", "hisham"), "مدير الحسابات", Decimal("15000")),
]


def _match(names):
    q = Q()
    for n in names:
        q |= Q(user__first_name__icontains=n) | Q(user__last_name__icontains=n) | Q(user__username__icontains=n)
    return list(EmployeeProfile.objects.filter(q, is_active=True).select_related("user"))


class Command(BaseCommand):
    help = "يطبق لائحة الشغل (المواعيد والمرتبات) على الموظفين. ضيف --yes للتنفيذ"

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true")
        parser.add_argument("--no-salaries", action="store_true", help="المواعيد والإجازات بس من غير المرتبات")

    def handle(self, *args, **o):
        profiles = list(EmployeeProfile.objects.filter(is_active=True))
        self.stdout.write(f"المواعيد: {len(profiles)} موظف ← من 3 العصر لـ 12 بالليل، سماح 15 دقيقة، أوفر تايم ×2، "
                          "4 أيام إجازة في الشهر من غير إجازة أسبوعية ثابتة")
        plan = []
        if not o["no_salaries"]:
            for names, title, salary in STRUCTURE:
                found = _match(names)
                if len(found) == 1:
                    plan.append((found[0], title, salary))
                    self.stdout.write(f"  ✓ {found[0]} ← {title} بمرتب {salary:,.0f}")
                else:
                    who = "، ".join(str(p) for p in found) or "مفيش"
                    self.stdout.write(f"  ✗ {names[0]} ({title}): لقيت {who} — عدّله بإيدك من صفحة الموظفين")
        if not o["yes"]:
            self.stdout.write("ده عرض بس. شغّله تاني بـ --yes عشان يتنفذ")
            return
        for p in profiles:
            p.shift_start, p.shift_end, p.grace_minutes = time(15), time(0), 15
            p.overtime_rate, p.count_overtime, p.off_days, p.monthly_leave_days = Decimal("2"), True, "", 4
            p.save()
        for p, title, salary in plan:
            EmployeeProfile.objects.filter(pk=p.pk).update(job_title=title, monthly_salary=salary)
        self.stdout.write(self.style.SUCCESS("اتطبقت اللائحة"))
