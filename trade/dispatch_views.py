"""المخازن: إذن الصرف (نقل رصيد بين المخازن)، طلبات الصرف للمخزن، وفواتير التسليم للسيلز.

- إذن الصرف بيتعمل من لوحة الإدارة (بنود بكود الصنف)، وهنا القايمة والطباعة و"استلمت" للمستلم.
- طلبات الصرف: فواتير البيع "من المخزن" اللي لسه بتتجهز (الكود والاسم واللون والعدد بس).
- فواتير التسليم: السيلز بيدوس "جاري التسليم" و"تم التسليم" (الفلوس بتتسجل وقت التسليم).
"""
from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import fulfillment
from .models import SaleInvoice, StockTransfer
from .notify import log_event
from .pos_views import SHOP_NAME


def _need(user, perm):
    if not user.has_perm(perm):
        raise PermissionDenied


# ---------------------------------------------------------------- إذن الصرف
@staff_member_required
def dispatch_list(request):
    _need(request.user, "trade.view_stocktransfer")
    qs = (StockTransfer.objects.select_related("from_warehouse", "to_warehouse", "sale_invoice", "received_by",
                                               "created_by")
          .prefetch_related("items").order_by("-date", "-id"))
    status = request.GET.get("status", "")
    if status == "draft":
        qs = qs.filter(status=StockTransfer.DRAFT)
    elif status == "waiting":
        qs = qs.filter(status=StockTransfer.SENT, received=False)
    return render(request, "trade/dispatch_list.html", {
        **admin.site.each_context(request), "title": "إذن صرف", "transfers": qs[:200], "status": status,
        "can_add": request.user.has_perm("trade.add_stocktransfer"),
        "can_send": request.user.has_perm("trade.change_stocktransfer")})


@staff_member_required
@require_POST
def dispatch_action(request, pk):
    """تأكيد الصرف (الكمية بتتنقل) أو "استلمت" (المستلم بيعلّم)"""
    _need(request.user, "trade.change_stocktransfer")
    tr = get_object_or_404(StockTransfer, pk=pk)
    action = request.POST.get("action")
    try:
        if action == "send":
            if tr.sale_invoice_id:
                raise ValidationError("إذن الفاتورة بيتصرف من \"طلبات الصرف\" لما الأصناف تتجهز")
            tr.send()
            log_event(f"🚚 إذن صرف #{tr.pk}: {tr.from_warehouse} ← {tr.to_warehouse} ({tr.pieces} قطعة)",
                      user=request.user)
            messages.success(request, f"اتصرف إذن #{tr.pk} واتنقلت الكمية لـ {tr.to_warehouse}")
        elif action == "receive":
            if tr.status != StockTransfer.SENT:
                raise ValidationError("الإذن لسه ما اتصرفش")
            tr.received = request.POST.get("received") == "1"
            tr.received_by = request.user if tr.received else None
            tr.received_at = timezone.now() if tr.received else None
            tr.save(update_fields=["received", "received_by", "received_at"])
            if tr.received:
                log_event(f"📥 استلام إذن صرف #{tr.pk} في {tr.to_warehouse}", user=request.user)
            messages.success(request, f"إذن #{tr.pk}: " + ("اتسجل إنه استلم" if tr.received else "اتشال الاستلام"))
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect(request.POST.get("next") or "dispatch_list")


@staff_member_required
def dispatch_print(request):
    """طباعة إذن صرف أو أكتر (?ids=1,2): كود الصنف، اسم الصنف، التصنيف، اللون، الكمية، المستلم"""
    _need(request.user, "trade.view_stocktransfer")
    ids = [int(x) for x in request.GET.get("ids", "").split(",") if x.strip().isdigit()]
    transfers = (StockTransfer.objects.filter(pk__in=ids)
                 .select_related("from_warehouse", "to_warehouse", "sale_invoice__customer", "received_by")
                 .prefetch_related("items__variant__model").order_by("id"))
    notes = []
    for tr in transfers:
        rows = [{"code": i.variant.model.code, "name": i.variant.model.name,
                 "category": i.variant.model.get_category_display(), "color": i.variant.color, "size": i.variant.size,
                 "qty": i.quantity} for i in tr.items.all()]
        notes.append({"tr": tr, "rows": rows, "pieces": sum(r["qty"] for r in rows)})
    return render(request, "trade/dispatch_print.html", {"notes": notes, "shop_name": SHOP_NAME})


# ---------------------------------------------------------------- طلبات الصرف (المخزن)
@staff_member_required
def prep_requests(request):
    _need(request.user, "trade.prepare_saleinvoice")
    if request.method == "POST":
        inv = get_object_or_404(SaleInvoice, pk=request.POST.get("invoice"))
        ids = [int(x) for x in request.POST.getlist("ready") if x.isdigit()]
        try:
            done = fulfillment.mark_ready(inv, ids, request.user)
            messages.success(request, f"فاتورة #{inv.pk}: " + ("كل الأصناف جاهزة واتحطت في ستوك المحل، واتبعت للسيلز"
                                                                if done else "اتسجل الجاهز، ولسه فيه أصناف"))
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        return redirect("prep_requests")
    invoices = (SaleInvoice.objects.filter(fulfillment="preparing", is_confirmed=False)
                .select_related("customer", "created_by").order_by("id"))
    rows = []
    for inv in invoices:
        tr = inv.transfers.filter(status=StockTransfer.DRAFT).prefetch_related("items__variant__model").first()
        rows.append({"inv": inv, "items": list(tr.items.all()) if tr else []})
    return render(request, "trade/prep_requests.html", {
        **admin.site.each_context(request), "title": "طلبات الصرف", "rows": rows})


# ---------------------------------------------------------------- فواتير من المخزن (السيلز)
@staff_member_required
def deliveries(request):
    _need(request.user, "trade.add_saleinvoice")
    if request.method == "POST":
        inv = get_object_or_404(SaleInvoice, pk=request.POST.get("invoice"))
        if inv.created_by_id != request.user.pk and not request.user.has_perm("trade.approve_saleinvoice"):
            raise PermissionDenied
        try:
            if request.POST.get("action") == "delivering":
                fulfillment.set_delivering(inv, request.user)
                messages.success(request, f"فاتورة #{inv.pk}: جاري التسليم")
            elif request.POST.get("action") == "delivered":
                fulfillment.deliver(inv, request.user)
                messages.success(request, f"فاتورة #{inv.pk}: تم التسليم واتسجلت الفلوس")
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        return redirect("deliveries")
    qs = (SaleInvoice.objects.filter(source="warehouse")
          .exclude(fulfillment="").select_related("customer", "created_by").order_by("-id"))
    if not request.user.has_perm("trade.approve_saleinvoice"):
        qs = qs.filter(created_by=request.user)
    open_ = [i for i in qs if not i.is_confirmed]
    done = [i for i in qs if i.is_confirmed][:20]
    return render(request, "trade/deliveries.html", {
        **admin.site.each_context(request), "title": "فواتير من المخزن", "open": open_, "done": done})



# ---------------------------------------------------------------- استلام المرتجعات (المخزن)
@staff_member_required
def return_receipts(request):
    """مرتجعات العملاء والموردين اللي المحاسب عملها ومستنية المخزن يستلم/يسلّم ويأكد"""
    from .models import PurchaseReturn, SaleReturn
    _need(request.user, "trade.receive_return")
    if request.method == "POST":
        kind, pk = request.POST.get("kind"), request.POST.get("pk")
        model = SaleReturn if kind == "sale" else PurchaseReturn
        ret = get_object_or_404(model, pk=pk, is_confirmed=False)
        try:
            ret.confirm()
            ret.received_by = request.user
            ret.save(update_fields=["received_by"])
            where = ret.warehouse or "المخزن الرئيسي"
            if kind == "sale":
                msg = f"📥 المخزن استلم مرتجع عميل #{ret.pk} (فاتورة #{ret.invoice_id}) في {where} — {ret.total:,.2f}"
            else:
                msg = f"📤 المخزن سلّم مرتجع مورد #{ret.pk} لـ {ret.supplier} من {where} — {ret.total:,.2f}"
            log_event(msg, user=request.user)
            messages.success(request, msg.split(" ", 1)[1])
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        return redirect("return_receipts")
    sales = (SaleReturn.objects.filter(is_confirmed=False).select_related("invoice__customer", "warehouse",
                                                                           "created_by")
             .prefetch_related("items__sale_item__variant__model").order_by("id"))
    purchases = (PurchaseReturn.objects.filter(is_confirmed=False).select_related("supplier", "warehouse")
                 .prefetch_related("items__variant__model").order_by("id"))
    rows = []
    for r in sales:
        rows.append({"kind": "sale", "ret": r, "title": f"مرتجع عميل #{r.pk} — {r.invoice.customer.name if r.invoice.customer_id else 'عميل نقدي'}",
                     "action": "استلمت البضاعة", "where": r.warehouse or "المخزن الرئيسي",
                     "items": [(i.sale_item.variant, i.quantity) for i in r.items.all()]})
    for r in purchases:
        rows.append({"kind": "purchase", "ret": r, "title": f"مرتجع مورد #{r.pk} — {r.supplier}",
                     "action": "سلّمت البضاعة للمورد", "where": r.warehouse or "المخزن الرئيسي",
                     "items": [(i.variant, i.quantity) for i in r.items.all()]})
    return render(request, "trade/return_receipts.html", {
        **admin.site.each_context(request), "title": "استلام المرتجعات", "rows": rows})
