"""حساب المرتبات من البصمة والإجازات، وكشف حساب الموظف — حسب لائحة الشغل:

لكل يوم في الشهر (لحد النهارده):
  - يوم إجازة أسبوعية ثابتة (لو متحدد في ملف الموظف): مش بيتحسب.
  - إجازة متوافق عليها: مدفوعة (شهرية/سنوية/مرضي/وفاة/زواج)، و"من غير مرتب" بتتخصم يوم.
  - مفيش بصمة: غياب = خصم أجر يومين (ABSENCE_DAYS).
  - التأخير عن ميعاد الحضور (شرايح): لحد السماح (15 دقيقة) من غير خصم، بعده لحد ساعة = ربع يوم،
    لحد ساعتين = نص يوم، أكتر = يوم. الإذن المتوافق عليه بيتطرح من التأخير.
  - إذن ربع ساعة × 4 مرات في الشهر من غير خصم (PERMITS): بيغطي تأخير لحد ربع ساعة بعد السماح، أو خروج بدري لحد ربع ساعة.
  - الخروج بدري: بيتخصم بالدقيقة.
  - الأوفر تايم بالساعة × المعامل (اللائحة: الساعة بساعتين): بعد الانصراف بنص ساعة لحد 7 الصبح،
    وقبل الحضور (من 3 ساعات قبل الميعاد لحد نص ساعة قبله).
  - بدل الإجازة الشهرية: كل يوم من الإجازة الشهرية ما اتاخدش = أجر يومين (للشهر اللي خلص، ولو مفيش إجازة أسبوعية ثابتة).
"""
import calendar
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import Attendance, EmployeeProfile, EmployeeTxn, Expense, LeaveRequest

ZERO = Decimal("0")
CENT = Decimal("0.01")

# ===== لائحة الشغل =====
LATE_TIERS = [(60, Decimal("0.25")), (120, Decimal("0.5"))]   # لحد كام دقيقة من الميعاد ← جزء من اليوم، وبعدها يوم
ABSENCE_DAYS = Decimal("2")          # الغياب = خصم أجر يومين
LEAVE_ALLOWANCE_DAYS = Decimal("2")  # بدل يوم الإجازة الشهرية اللي ما اتاخدش = أجر يومين
PERMITS = 4                          # إذن ربع ساعة × 4 مرات في الشهر
PERMIT_MINUTES = 15
OT_AFTER = 30                        # الأوفر تايم بعد الانصراف بنص ساعة (لحد 7 الصبح)
OT_BEFORE_FROM, OT_BEFORE_TO = 180, 30   # وقبل الحضور: من 3 ساعات لحد نص ساعة قبل الميعاد
PAID_LEAVE_MAX = {"death": 2, "marriage": 7}   # أقصى أيام للإجازات دي (مدفوعة)
LEAVE_NOTICE_DAYS = 2                # طلب الإجازة الشهرية/السنوية قبلها بيومين
ADVANCE_FROM_DAY = 16                # السلفة بعد نص الشهر
ADVANCE_MAX_SHARE = Decimal("1") / 3     # في حدود تلت المرتب


def late_fraction(minutes, grace):
    """جزء اليوم اللي بيتخصم على تأخير (دقايق من ميعاد الحضور)"""
    if minutes <= grace:
        return ZERO
    for limit, frac in LATE_TIERS:
        if minutes <= limit:
            return frac
    return Decimal("1")


def _minutes(t1, t2):
    return int((datetime.combine(date.min, t2) - datetime.combine(date.min, t1)).total_seconds() // 60)


def _shift_dt(d, t, start):
    """ميعاد الوردية t في يوم الشغل d: لو قبل بداية يوم الشغل (7:01 الصبح) يبقى في اليوم اللي بعده"""
    dt = timezone.make_aware(datetime.combine(d, t))
    return dt + timedelta(days=1) if dt < start else dt


def month_bounds(period):
    y, m = (int(x) for x in period.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def month_stats(profile, period, today=None):
    from .attendance import current_work_day, day_filter, day_start, work_day
    today = today or current_work_day()
    first, last = month_bounds(period)
    last = min(last, today)
    first = max(first, profile.start_date)   # قبل ما يتسجل في السيستم مش غياب
    user = profile.user
    shift_min = max(1, _minutes(profile.shift_start, profile.shift_end) % 1440)   # الوردية ممكن تعدي نص الليل
    leaves = list(LeaveRequest.objects.filter(user=user, status=LeaveRequest.APPROVED,
                                              start_date__lte=last, end_date__gte=first))
    punches = {}
    for p in Attendance.objects.filter(user=user, **day_filter(first, last)).order_by("at", "id"):
        punches.setdefault(work_day(p.at), []).append(p)
    st = {"work_days": 0, "present": 0, "absent": 0, "paid_leave": 0, "unpaid_leave": 0, "monthly_leave": 0,
          "late": 0, "early": 0, "excused": 0, "overtime": 0, "late_days": ZERO, "permits": 0, "days": []}
    d = first
    while d <= last:
        if d.weekday() in profile.off_set:
            d += timedelta(days=1)
            continue
        st["work_days"] += 1
        day_leaves = [lv for lv in leaves if lv.start_date <= d <= lv.end_date]
        full = next((lv for lv in day_leaves if lv.kind != "permission"), None)
        ps = punches.get(d, [])
        row = {"date": d, "status": "", "late": 0, "early": 0, "overtime": 0, "late_frac": ZERO, "permit": False}
        if full:
            key = "unpaid_leave" if full.kind == "unpaid" else "paid_leave"
            st[key] += 1
            if full.kind == "monthly":
                st["monthly_leave"] += 1
            row["status"] = full.get_kind_display()
        elif not ps:
            if d < today:   # النهارده لسه ما خلصش
                st["absent"] += 1
                row["status"] = "غياب"
            else:
                row["status"] = "لسه"
        else:
            st["present"] += 1
            row["status"] = "حضور"
            first_in = next((p for p in ps if p.kind == "in"), None)
            last_out = next((p for p in reversed(ps) if p.kind == "out"), None)
            # مواعيد الوردية كتواريخ كاملة جوه يوم الشغل (الانصراف بعد نص الليل = نفس اليوم)
            ds = day_start(d)
            start_dt = _shift_dt(d, profile.shift_start, ds)
            end_dt = _shift_dt(d, profile.shift_end, ds)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)
            excuse = sum(int((lv.hours or 0) * 60) for lv in day_leaves if lv.kind == "permission")
            late_raw = 0
            if first_in:
                late_raw = max(0, int((first_in.at - start_dt).total_seconds() // 60))
                if profile.count_overtime:          # جه بدري: من 3 ساعات قبل الميعاد لحد نص ساعة قبله
                    a = max(first_in.at, start_dt - timedelta(minutes=OT_BEFORE_FROM))
                    b = start_dt - timedelta(minutes=OT_BEFORE_TO)
                    if a < b:
                        row["overtime"] += int((b - a).total_seconds() // 60)
            if last_out:
                diff = int((end_dt - last_out.at).total_seconds() // 60)
                if diff > 0:
                    row["early"] = diff
                elif profile.count_overtime:        # بعد الانصراف بنص ساعة لحد 7 الصبح
                    a = end_dt + timedelta(minutes=OT_AFTER)
                    b = min(last_out.at, ds + timedelta(days=1) - timedelta(minutes=1))
                    if a < b:
                        row["overtime"] += int((b - a).total_seconds() // 60)
            # الإذن المتوافق عليه بيتطرح من التأخير الأول وبعدين من الخروج بدري
            used = min(excuse, late_raw)
            late = late_raw - used
            used_early = min(excuse - used, row["early"])
            row["early"] -= used_early
            st["excused"] += used + used_early
            g = profile.grace_minutes
            if g < late <= g + PERMIT_MINUTES and st["permits"] < PERMITS:      # إذن ربع ساعة
                st["permits"] += 1
                row["permit"] = True
                st["excused"] += late
                late = 0
            elif 0 < row["early"] <= PERMIT_MINUTES and st["permits"] < PERMITS:
                st["permits"] += 1
                row["permit"] = True
                st["excused"] += row["early"]
                row["early"] = 0
            row["late"] = max(0, late - g) if late > g else 0
            row["late_frac"] = late_fraction(late, g)
            st["late_days"] += row["late_frac"]
            st["late"] += row["late"]
            st["early"] += row["early"]
            st["overtime"] += row["overtime"]
        st["days"].append(row)
        d += timedelta(days=1)

    salary = profile.monthly_salary
    day_rate = salary / 30
    minute_rate = day_rate / shift_min
    # بدل الإجازة الشهرية: للشهر اللي خلص بس، ولو الموظف مالوش إجازة أسبوعية ثابتة
    m_first, m_last = month_bounds(period)
    allowance_days = 0
    if profile.monthly_leave_days and not profile.off_set and m_last < today:
        allowed = Decimal(profile.monthly_leave_days)
        if first > m_first:                   # بدأ في نص الشهر: بالنسبة
            allowed = (allowed * ((m_last - first).days + 1) / ((m_last - m_first).days + 1)).quantize(
                Decimal("1"), ROUND_HALF_UP)
        allowance_days = max(0, int(allowed) - st["monthly_leave"])
    st.update({
        "salary": salary,
        "day_rate": day_rate.quantize(CENT),
        "absence_deduction": (day_rate * (ABSENCE_DAYS * st["absent"] + st["unpaid_leave"])).quantize(CENT, ROUND_HALF_UP),
        "late_minutes": st["late"],
        "late_deduction": (day_rate * st["late_days"] + minute_rate * st["early"]).quantize(CENT, ROUND_HALF_UP),
        "overtime_pay": (minute_rate * st["overtime"] * profile.overtime_rate).quantize(CENT, ROUND_HALF_UP),
        "leave_allowance_days": allowance_days,
        "leave_allowance": (day_rate * LEAVE_ALLOWANCE_DAYS * allowance_days).quantize(CENT, ROUND_HALF_UP),
    })
    st["net"] = max(ZERO, salary - st["absence_deduction"] - st["late_deduction"] + st["overtime_pay"]
                    + st["leave_allowance"])
    st["advances"] = advances_total(profile.user, period)
    st["to_pay"] = max(ZERO, st["net"] - st["advances"])
    return st


def payroll_rows(period, today=None):
    rows = []
    for prof in EmployeeProfile.objects.filter(is_active=True).select_related("user"):
        st = month_stats(prof, period, today)
        done = EmployeeTxn.objects.filter(user=prof.user, kind="salary", period=period).first()
        rows.append({"profile": prof, "st": st, "done": done})
    return rows


@transaction.atomic
def approve_payroll(period, user, today=None):
    """يسجل مرتب الشهر في كشف حساب كل موظف (مرة واحدة للشهر) ومصروف بنفس القيمة"""
    created = 0
    for r in payroll_rows(period, today):
        if r["done"] or r["st"]["net"] <= 0:
            continue
        st, prof = r["st"], r["profile"]
        details = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in st.items() if k != "days"}
        EmployeeTxn.objects.create(user=prof.user, kind="salary", amount=st["net"], period=period,
                                   date=month_bounds(period)[1], details=details, created_by=user,
                                   description=f"مرتب {period}: أساسي {st['salary']:,.2f} − غياب "
                                               f"{st['absence_deduction']:,.2f} − تأخير {st['late_deduction']:,.2f}"
                                               f" + أوفر تايم {st['overtime_pay']:,.2f}"
                                               + (f" + بدل إجازة {st['leave_allowance']:,.2f}" if st["leave_allowance"] else ""))
        Expense.objects.create(title=f"مرتب {prof} — {period}", amount=st["net"], date=month_bounds(period)[1])
        created += 1
    return created


def balance(user):
    total = ZERO
    for t in EmployeeTxn.objects.filter(user=user).only("kind", "amount"):
        total += t.signed
    return total


def employee_statement(user, d1=None, d2=None):
    """كشف حساب الموظف بنفس شكل كشوف العملاء والموردين (PDF/Excel)"""
    from .statements import _finish
    rows = []
    for t in EmployeeTxn.objects.filter(user=user):
        debit = t.amount if t.kind in EmployeeTxn.PLUS else ZERO
        credit = ZERO if t.kind in EmployeeTxn.PLUS else t.amount
        rows.append((t.date, 0, t.pk, {"kind": t.get_kind_display(), "ref": t.description[:60],
                                       "debit": debit, "credit": credit}))
    entries, totals = _finish(rows, d1, d2)
    name = user.get_full_name() or user.get_username()
    return {"kind": "employee", "title": f"كشف حساب موظف: {name}", "name": name, "phone": "",
            "entries": entries, "totals": totals, "debit_label": "مستحق (مرتب ومكافآت)",
            "credit_label": "اتصرف (سلف وخصومات ومرتب)", "balance_label": "الباقي له"}


def advances_total(user, period):
    first, last = month_bounds(period)
    return (EmployeeTxn.objects.filter(user=user, kind="advance", date__range=(first, last))
            .aggregate(s=Sum("amount"))["s"] or ZERO)


def advance_error(user, amount, d):
    """قواعد السلفة: بعد نص الشهر، ومجموع سلف الشهر في حدود تلت المرتب. بيرجّع رسالة الغلط أو فاضي."""
    prof = EmployeeProfile.objects.filter(user=user).first()
    if prof is None or not prof.monthly_salary:
        return "الموظف ده مالوش مرتب متسجل"
    if d.day < ADVANCE_FROM_DAY:
        return f"السلفة بعد نص الشهر بس (من يوم {ADVANCE_FROM_DAY})"
    limit = (prof.monthly_salary * ADVANCE_MAX_SHARE).quantize(CENT)
    taken = advances_total(user, d.strftime("%Y-%m"))
    if taken + amount > limit:
        return f"السلف في حدود تلت المرتب ({limit:,.2f}) — اتاخد الشهر ده {taken:,.2f}، والباقي {max(ZERO, limit - taken):,.2f}"
    return ""
