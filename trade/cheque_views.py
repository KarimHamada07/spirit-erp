"""تقرير الشيكات (عملاء وموردين): المستحقة (تاريخها جه أو عدّى) والآجلة، بالشهر والسنة، وصرف/رفض الشيك."""
from datetime import date
from decimal import Decimal

from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .exports import xlsx_response
from .models import CashBox, Cheque
from .notify import fmt, log_event

ZERO = Decimal("0")
MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def cheque_report(year, month=None, direction="", status="pending", today=None):
    today = today or timezone.localdate()
    qs = Cheque.objects.select_related("customer", "supplier", "box", "settled_box").filter(due_date__year=year)
    if month:
        qs = qs.filter(due_date__month=month)
    if direction in ("in", "out"):
        qs = qs.filter(direction=direction)
    if status in dict(Cheque.STATUSES):
        qs = qs.filter(status=status)
    rows = list(qs)
    pending = [c for c in rows if c.status == Cheque.PENDING]
    due = [c for c in pending if c.due_date <= today]
    later = [c for c in pending if c.due_date > today]

    def tot(lst, d):
        return sum((c.amount for c in lst if c.direction == d), ZERO)
    # ملخص الشهور للسنة (اللي لسه ما اتصرفش)
    by_month = []
    base = Cheque.objects.filter(due_date__year=year, status=Cheque.PENDING)
    if direction in ("in", "out"):
        base = base.filter(direction=direction)
    for m in range(1, 13):
        q = base.filter(due_date__month=m)
        i = q.filter(direction="in").aggregate(s=Sum("amount"))["s"] or ZERO
        o = q.filter(direction="out").aggregate(s=Sum("amount"))["s"] or ZERO
        by_month.append({"m": m, "name": MONTHS[m - 1], "in": i, "out": o, "net": i - o, "count": q.count()})
    for c in rows:
        c.days_left = (c.due_date - today).days
        c.days_ago = -c.days_left
    return {"rows": rows, "due": due, "later": later,
            "due_in": tot(due, "in"), "due_out": tot(due, "out"), "later_in": tot(later, "in"),
            "later_out": tot(later, "out"), "by_month": by_month,
            "year_in": sum((r["in"] for r in by_month), ZERO), "year_out": sum((r["out"] for r in by_month), ZERO)}


@staff_member_required
def cheques(request):
    if not request.user.has_perm("trade.view_cheque"):
        raise PermissionDenied
    today = timezone.localdate()
    year = _int(request.GET.get("year"), today.year)
    month = _int(request.GET.get("month"))
    month = month if month in range(1, 13) else None
    direction = request.GET.get("dir", "")
    status = request.GET.get("status", "pending")
    rep = cheque_report(year, month, direction, status, today)
    if request.GET.get("export") == "xlsx":
        heads = ["النوع", "العميل/المورد", "رقم الشيك", "البنك", "تاريخ الاستحقاق", "المبلغ", "الحالة", "الخزنة", "البيان"]
        data = [[c.get_direction_display(), str(c.party or ""), c.number, c.bank, c.due_date.isoformat(), c.amount,
                 c.get_status_display(), str(c.settled_box or c.box), c.description] for c in rep["rows"]]
        months = [[r["name"], r["in"], r["out"], r["net"], r["count"]] for r in rep["by_month"]]
        return xlsx_response([("الشيكات", heads, data),
                              (f"ملخص {year}", ["الشهر", "وارد", "صادر", "الصافي", "عدد"], months)],
                             f"cheques-{year}{'-%02d' % month if month else ''}")
    return render(request, "trade/cheques.html", {
        **admin.site.each_context(request), "title": "تقرير الشيكات", "rep": rep, "year": year, "month": month,
        "dir": direction, "status": status, "months": list(enumerate(MONTHS, 1)), "statuses": Cheque.STATUSES,
        "years": list(range(today.year - 2, today.year + 3)), "today": today,
        "boxes": CashBox.objects.filter(is_active=True).exclude(method__in=["cheque", "shipping"]),
        "can_act": request.user.has_perm("trade.change_cheque")})


@staff_member_required
@require_POST
def cheque_action(request, pk):
    if not request.user.has_perm("trade.change_cheque"):
        raise PermissionDenied
    c = get_object_or_404(Cheque, pk=pk)
    try:
        d = date.fromisoformat(request.POST.get("date", ""))
    except ValueError:
        d = timezone.localdate()
    try:
        if request.POST.get("do") == "bounce":
            c.bounce(request.user, d)
            log_event(f"⛔ شيك مرتجع: {c.number} {c.bank} — {c.party or ''} {fmt(c.amount)}"
                      + ("\nالدفعة اتلغت والمديونية رجعت" if c.direction == "in" and c.customer_id else ""),
                      audience="accountant")
            messages.warning(request, f"اتسجل الشيك {c.number} مرتجع")
        else:
            box = CashBox.objects.filter(pk=request.POST.get("box") or 0, is_active=True).first()
            if box is None:
                raise ValidationError("اختار البنك أو الخزنة")
            c.clear(box, request.user, d)
            log_event(f"✅ شيك اتصرف: {c.number} {c.bank} — {c.party or ''} {fmt(c.amount)} "
                      f"({'دخل' if c.direction == 'in' else 'خرج من'} {box})", audience="accountant")
            messages.success(request, f"اتسجل صرف الشيك {c.number}")
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect(request.POST.get("next") or "cheques")
