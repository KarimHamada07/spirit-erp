"""بيان القص: نفس شيت الإكسل (البيان الرئيسي / العملي / الفعلي / التكلفة / الاستلام) بيتحسب لوحده،
والاستلام من المصنع بالسيري بيدخل المخزن بالمقاس بتكلفة القطعة. الإضافة والتعديل من لوحة الإدارة."""
from decimal import Decimal

from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .exports import xlsx_response
from .models import CutSheet, Warehouse
from .notify import log_event
from .security import safe_back

Z = Decimal(0)


def _row(s):
    return {
        "s": s, "total": s.total_price, "piece_use": s.piece_use, "waste": s.waste, "net": s.net_received,
        "expected_use": s.expected_use, "expected_balance": s.expected_balance, "piece_cost": s.piece_fabric_cost,
        "actual_piece_use": s.actual_piece_use, "actual_piece_cost": s.actual_piece_fabric_cost,
        "actual_balance": s.actual_balance, "over": s.over_use, "extras": s.extras, "unit_cost": s.unit_cost,
        "received": s.received_pieces, "remaining": s.remaining, "receipts": list(s.receipts.all()),
        "series": len(s.series_sizes()),
    }


@staff_member_required
def cut_sheets(request):
    if not request.user.has_perm("trade.view_cutsheet"):
        raise PermissionDenied
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    qs = CutSheet.objects.select_related("model").prefetch_related("receipts", "model__variants")
    if q:
        qs = qs.filter(Q(model__code__icontains=q) | Q(model__name__icontains=q) | Q(fabric__icontains=q))
    rows = [_row(s) for s in qs]
    if status == "open":
        rows = [r for r in rows if r["remaining"] > 0 or not r["s"].pieces]
    elif status == "done":
        rows = [r for r in rows if r["s"].pieces and r["remaining"] <= 0]
    totals = {k: sum((r[k] for r in rows), Z) for k in ("total", "waste", "net", "expected_use", "expected_balance")}
    totals.update(received_qty=sum((r["s"].received_qty for r in rows), Z),
                  pieces=sum(r["s"].pieces for r in rows), received=sum(r["received"] for r in rows),
                  remaining=sum(r["remaining"] for r in rows),
                  actual_used=sum((r["s"].actual_used or Z for r in rows), Z),
                  actual_balance=sum((r["actual_balance"] or Z for r in rows), Z))
    if request.GET.get("format") == "xlsx":
        return _excel(rows)
    return render(request, "trade/cut_sheets.html", {
        **admin.site.each_context(request), "title": "بيان القص", "rows": rows, "totals": totals, "q": q,
        "status": status, "can_receive": request.user.has_perm("trade.add_cutreceipt"),
        "can_edit": request.user.has_perm("trade.change_cutsheet"),
        "can_add": request.user.has_perm("trade.add_cutsheet"),
        "warehouses": Warehouse.objects.filter(is_active=True).exclude(kind=Warehouse.FABRIC).order_by("id"),
    })


@staff_member_required
@require_POST
def cut_receive(request, pk):
    if not request.user.has_perm("trade.add_cutreceipt"):
        raise PermissionDenied
    sheet = get_object_or_404(CutSheet.objects.select_related("model"), pk=pk)
    wh = Warehouse.objects.filter(pk=request.POST.get("warehouse") or 0).first()
    try:
        r = sheet.receive(request.POST.get("series"), warehouse=wh, user=request.user,
                          note=request.POST.get("note", "").strip())
    except (ValidationError, ValueError) as e:
        messages.error(request, "، ".join(getattr(e, "messages", [str(e)])))
        return redirect(safe_back(request, "cut_sheets"))
    sizes = "، ".join(f"{s}: {n}" for s, n in r.sizes.items())
    log_event(f"🧵 استلام من المصنع: {sheet.model.code} {sheet.color} — {r.series} سيري = {r.pieces} قطعة ({sizes})"
              f"\nتكلفة القطعة {r.unit_cost:,.2f} — دخلت {wh or 'المخزن الرئيسي'}"
              f"\nالمتبقي عند المصنع: {sheet.remaining} قطعة", user=request.user)
    messages.success(request, f"اتستلم {r.series} سيري = {r.pieces} قطعة ({sizes}) ودخلوا المخزن بتكلفة "
                              f"{r.unit_cost:,.2f} للقطعة")
    return redirect(safe_back(request, "cut_sheets"))


def _n(v):
    return None if v is None else round(float(v), 3)


def _excel(rows):
    headers = ["الصنف", "الوحدة", "القماش/اللون", "لون الصنف", "السعر", "الكمية المستلمة", "الإجمالي", "عدد القطع",
               "وزن الفرشة", "قطع الفرشة", "وزن القطعة", "الهالك", "صافي القماش", "إجمالي وزن القطع", "الرصيد",
               "سعر القطعة", "وزن القماش الفعلي", "وزن القطعة الفعلي", "سعر القطعة الفعلي", "الرصيد الفعلي",
               "المصنعية", "الإكسسوار", "البطانة", "السالية", "الغسيل", "المصاريف", "النقل", "التكلفة"]
    max_rc = max([len(r["receipts"]) for r in rows] + [3])
    headers += [f"المستلم {i + 1}" for i in range(max_rc)] + ["المتبقي"]
    data = []
    for r in rows:
        s = r["s"]
        line = [s.model.code, s.get_unit_display(), s.fabric, s.color, _n(s.price), _n(s.received_qty), _n(r["total"]),
                s.pieces, _n(s.spread_weight), s.pieces_per_spread, _n(r["piece_use"]), _n(r["waste"]), _n(r["net"]),
                _n(r["expected_use"]), _n(r["expected_balance"]), _n(r["piece_cost"]), _n(s.actual_used),
                _n(r["actual_piece_use"]), _n(r["actual_piece_cost"]), _n(r["actual_balance"]),
                _n(s.labor), _n(s.accessories), _n(s.lining), _n(s.salia), _n(s.washing), _n(s.expenses),
                _n(s.transport), _n(r["unit_cost"])]
        rc = [x.pieces for x in r["receipts"]]
        data.append(line + rc + [None] * (max_rc - len(rc)) + [r["remaining"]])
    return xlsx_response([("بيان القص", headers, data)], "cut-sheet")
