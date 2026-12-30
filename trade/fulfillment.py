"""فاتورة البيع "من المخزن": طلب صرف ← تجهيز ← جاري التسليم ← تم التسليم.

1. السيلز يعمل الفاتورة ويختار "من المخزن": الفاتورة بتتحفظ من غير تأكيد (حالة الصرف = جاري التجهيز)،
   وبيتعمل إذن صرف مسودة من المخزن الرئيسي لستوك المحل مربوط بالفاتورة (ده "طلب الصرف" اللي بيظهر للمخزن).
2. مسؤول المخزن بيأكد كل صنف (اتجهز). أول ما كل الأصناف تتجهز: الإذن بيتصرف (الكمية بتخرج من الرئيسي
   وتدخل ستوك المحل محجوزة باسم الفاتورة)، والحالة = جاهزة، وطالب الصرف بتوصله رسالة.
3. السيلز يدوس "جاري التسليم"، وبعدين "تم التسليم": الفاتورة بتتأكد (بتخرج من الستوك) والفلوس بتتسجل
   (في الخزنة أو على حساب العميل).
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import CashBox, SaleInvoice, StockTransfer, StockTransferItem, Warehouse
from .notify import log_event


def _who(user):
    return (user.get_full_name() or user.get_username()) if user else "—"


@transaction.atomic
def open_request(invoice, user=None):
    """يحوّل الفاتورة لطلب صرف من المخزن (لو مش متعمل)"""
    if invoice.is_confirmed:
        raise ValidationError("الفاتورة مؤكدة بالفعل")
    main, shop = Warehouse.main(), Warehouse.shop()
    if main is None or shop is None:
        raise ValidationError("لازم يبقى فيه مخزن رئيسي وستوك محل")
    invoice.source, invoice.fulfillment = "warehouse", "preparing"
    invoice.save(update_fields=["source", "fulfillment"])
    tr = invoice.transfers.filter(status=StockTransfer.DRAFT).first()
    if tr is None:
        tr = StockTransfer.objects.create(from_warehouse=main, to_warehouse=shop, sale_invoice=invoice,
                                          created_by=user, notes=f"طلب صرف لفاتورة بيع #{invoice.pk}")
    tr.items.all().delete()
    for it in invoice.items.all():
        StockTransferItem.objects.create(transfer=tr, variant_id=it.variant_id, quantity=it.quantity)
    log_event(f"📦 طلب صرف جديد: فاتورة بيع #{invoice.pk} ({invoice.customer.name if invoice.customer_id else 'عميل نقدي'}) "
              f"— {invoice.pieces} قطعة. المخزن يجهزها من \"طلبات الصرف\"", user=user)
    return tr


@transaction.atomic
def mark_ready(invoice, item_ids, user=None):
    """مسؤول المخزن بيأكد الأصناف اللي اتجهزت. لما الكل يتجهز: الكمية بتتنقل لستوك المحل محجوزة للفاتورة"""
    if invoice.fulfillment != "preparing":
        raise ValidationError("الفاتورة دي مش في التجهيز")
    tr = invoice.transfers.filter(status=StockTransfer.DRAFT).first()
    if tr is None:
        raise ValidationError("مفيش طلب صرف للفاتورة دي")
    tr.items.filter(pk__in=item_ids).update(ready=True)
    if tr.items.filter(ready=False).exists():
        return False
    tr.send()                                            # بيتأكد من رصيد الرئيسي
    tr.received, tr.received_by = True, user
    from django.utils import timezone
    tr.received_at = timezone.now()
    tr.save(update_fields=["received", "received_by", "received_at"])
    invoice.fulfillment = "ready"
    invoice.save(update_fields=["fulfillment"])
    seller = invoice.created_by
    log_event(f"✅ أصناف فاتورة بيع #{invoice.pk} جاهزة في ستوك المحل"
              + (f"\n{_who(seller)}: تقدر تسلّمها للعميل" if seller else ""), user=user)
    return True


@transaction.atomic
def set_delivering(invoice, user=None):
    if invoice.fulfillment != "ready":
        raise ValidationError("الفاتورة لسه مش جاهزة")
    invoice.fulfillment = "delivering"
    invoice.save(update_fields=["fulfillment"])


@transaction.atomic
def deliver(invoice, user=None):
    """تم التسليم: الفاتورة بتتأكد (بتخرج من ستوك المحل) والفلوس بتتسجل"""
    from .treasury import record_sale_payments
    if invoice.fulfillment not in ("ready", "delivering"):
        raise ValidationError("الفاتورة لسه مش جاهزة للتسليم")
    if invoice.approval == "pending":
        raise ValidationError("الفاتورة مستنية موافقة مدير الحسابات (حد الائتمان أو التاريخ)")
    if invoice.approval == "rejected":
        raise ValidationError("الفاتورة اترفضت")
    invoice.confirm()
    allocations = []
    for p in invoice.payment_plan or []:
        if p.get("box") == "account":
            continue
        box = CashBox.objects.filter(pk=p.get("box")).first()
        if box is None:
            raise ValidationError("خزنة السداد مش موجودة")
        allocations.append((box, Decimal(p["amount"]), p.get("cheque")))
    if allocations or invoice.payment_plan:
        record_sale_payments(invoice, allocations)
    log_event(f"🤝 اتسلّمت فاتورة بيع #{invoice.pk} للعميل "
              f"({invoice.customer.name if invoice.customer_id else 'عميل نقدي'}) — {invoice.total:,.2f}", user=user)


def ready_for(user):
    return SaleInvoice.objects.filter(fulfillment__in=["ready", "delivering"], is_confirmed=False, created_by=user)
