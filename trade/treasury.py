"""الخزينة: كل حركة فلوس (بيع، تحصيل، سداد مورد، تحويل، مرتجع) بتمر من هنا.

الخزن: كاش لكل شخص (دالي، كريم، المحل)، إنستاباي، محفظة، تحويل بنكي، وشركة الشحن (المستحق عندها).
"""
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import (CashBox, CashEntry, CashTransfer, CommissionRate, OnlineOrder,
                     Payment, Seller, SaleInvoice, Supplier, SupplierPayment)

ZERO = Decimal("0")

DEFAULT_BOXES = [
    ("كاش دالي", "cash", "دالي"),
    ("كاش كريم", "cash", "كريم"),
    ("كاش المحل", "cash", "المحل"),
    ("إنستاباي دالي", "instapay", "دالي"),
    ("محفظة كريم", "wallet", "كريم"),
    ("تحويل بنكي", "bank", "المحل"),
    ("شركة الشحن", "shipping", "شركة الشحن"),
    ("شيكات واردة (تحت التحصيل)", "cheque", "واردة"),
    ("شيكات صادرة", "cheque", "صادرة"),
]
DEFAULT_SELLERS = [
    ("خالد فلكس", True),
    ("عمرو عصام", True),
    ("محمد أسامة", True),
    ("مباشر", False),
]
# نوع الخزنة -> طريقة الدفع المسجلة على الدفعة
PAYMENT_METHOD_FOR_BOX = {"cash": "cash", "instapay": "instapay", "wallet": "wallet",
                          "bank": "transfer", "shipping": "shipping", "cheque": "cheque"}


# العهد لكل نوع سداد في فاتورة البيع (بتتعمل لو مش موجودة بنفس النوع والشخص؛ تقدر تقفل أي واحدة من "الخزن")
CUSTODY_BOXES = {
    "cash": ["المحل", "كريم", "دالي", "محمد أسامة", "فليكس", "هشام", "محمد طارق", "أحمد طارق"],
    "wallet": ["كريم", "محمد أسامة", "فليكس", "هشام"],
    "instapay": ["دالي", "هشام", "محمد طارق", "أحمد طارق"],
    "bank": ["دالي", "محمد طارق", "أحمد طارق"],
}
_BOX_PREFIX = {"cash": "كاش", "wallet": "محفظة", "instapay": "إنستاباي", "bank": "تحويل بنكي"}


def ensure_custody_boxes():
    for method, holders in CUSTODY_BOXES.items():
        for holder in holders:
            if not CashBox.objects.filter(method=method, holder=holder).exists():
                CashBox.objects.get_or_create(name=f"{_BOX_PREFIX[method]} {holder}",
                                              defaults={"method": method, "holder": holder})


DEFAULT_WAREHOUSES = [("المخزن الرئيسي", "main"), ("ستوك المحل", "shop"), ("مخزن المصنع", "factory"),
                      ("مخزن القماش", "fabric")]


def ensure_warehouses():
    from .models import Warehouse
    for name, kind in DEFAULT_WAREHOUSES:
        if not Warehouse.objects.filter(kind=kind).exists():
            Warehouse.objects.get_or_create(name=name, defaults={"kind": kind})


def ensure_defaults(using="default", **kwargs):
    """بيتنفذ بعد كل migrate: يضيف الخزن والبائعين ونسب العمولة لو مش موجودين (من غير ما يمسح أي تعديل)"""
    for name, method, holder in DEFAULT_BOXES:
        CashBox.objects.get_or_create(name=name, defaults={"method": method, "holder": holder})
    ensure_custody_boxes()
    ensure_warehouses()
    for name, commissionable in DEFAULT_SELLERS:
        Seller.objects.get_or_create(name=name, defaults={"is_commissionable": commissionable})
    for channel, _label in CommissionRate.CHANNELS:
        CommissionRate.objects.get_or_create(channel=channel)


@transaction.atomic
def record_sale_payments(invoice, allocations):
    """allocations = [(box, amount)] أو [(box, amount, cheque)] لو الدفع بشيك. الكاش لازم يتدفع كله.
    الآجل ممكن يتدفع جزء ويفضل الباقي على العميل."""
    allocations = [tuple(a) + (None,) * (3 - len(a)) for a in allocations]
    total = invoice.total
    paid = sum((a[1] for a in allocations), ZERO)
    if invoice.payment_type == "cash":
        if paid != total:
            raise ValidationError(f"مجموع طرق الدفع ({paid:.2f}) لازم يساوي إجمالي الفاتورة ({total:.2f})")
        for box, amt, chq in allocations:
            if amt > 0:
                CashEntry.post(box, amt, "sale", f"بيع #{invoice.pk}",
                               invoice=invoice, customer=invoice.customer, cheque=chq)
        return
    if paid > total:
        raise ValidationError("المدفوع أكبر من إجمالي الفاتورة")
    for box, amt, chq in allocations:
        if amt > 0:
            record_customer_payment(invoice.customer, box, amt, invoice.date,
                                    invoice=invoice, notes="مقدم", cheque=chq)


@transaction.atomic
def record_customer_payment(customer, box, amount, pay_date=None, invoice=None, notes="", cheque=None):
    """تحصيل من عميل: بيتسجل كدفعة على حسابه (وبيسقط من كشف حسابه) وكحركة في الخزنة"""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("المبلغ لازم يكون أكبر من صفر")
    pay_date = pay_date or timezone.localdate()
    payment = Payment.objects.create(
        customer=customer, invoice=invoice, box=box, amount=amount, date=pay_date,
        method=PAYMENT_METHOD_FOR_BOX[box.method], notes=notes[:200])
    CashEntry.post(box, amount, "payment", f"تحصيل من {customer.name}", date=pay_date,
                   invoice=invoice, customer=customer, cheque=cheque)
    return payment


@transaction.atomic
def record_supplier_payment(supplier, box, amount, pay_date=None, notes="", cheque=None):
    """سداد للمورد. ينفع يبقى أكتر من المستحق: الزيادة بتبقى دفعة مقدمة تحت الحساب (رصيده بيبقى سالب = لينا عنده)"""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("المبلغ لازم يكون أكبر من صفر")
    pay_date = pay_date or timezone.localdate()
    payment = SupplierPayment.objects.create(supplier=supplier, box=box, amount=amount,
                                             date=pay_date, notes=notes[:200])
    CashEntry.post(box, -amount, "supplier_payment", f"سداد {supplier.name}", date=pay_date,
                   supplier=supplier, cheque=cheque)
    return payment


@transaction.atomic
def record_supplier_refund(supplier, box, amount, pay_date=None, notes="", cheque=None):
    """المورد رجّعلنا فلوس من اللي دفعناه مقدم (داخلة الخزنة). مينفعش أكتر من اللي لينا عنده"""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("المبلغ لازم يكون أكبر من صفر")
    ours = -supplier.balance
    if amount > ours:
        raise ValidationError(f"لينا عند المورد {max(ours, ZERO):.2f} بس" if ours > 0
                              else "مفيش فلوس لينا عند المورد ده عشان نستردها")
    pay_date = pay_date or timezone.localdate()
    payment = SupplierPayment.objects.create(supplier=supplier, box=box, amount=amount, kind=SupplierPayment.REFUND,
                                             date=pay_date, notes=notes[:200])
    CashEntry.post(box, amount, "supplier_refund", f"استرداد من {supplier.name}", date=pay_date, supplier=supplier,
                   cheque=cheque)
    return payment


@transaction.atomic
def create_transfer(from_box, to_box, amount, transfer_date=None, note="", user=None):
    """تحويل بين خزنتين (نقل العهد). ولاستلام فلوس من شركة الشحن: تحويل من خزنة الشحن للخزنة اللي استلمت"""
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("المبلغ لازم يكون أكبر من صفر")
    transfer_date = transfer_date or timezone.localdate()
    t = CashTransfer(from_box=from_box, to_box=to_box, amount=amount, date=transfer_date,
                     note=note[:200], created_by=user)
    t.clean()
    t.save()
    CashEntry.post(from_box, -amount, "transfer", f"تحويل إلى {to_box}", date=transfer_date,
                   transfer=t)
    CashEntry.post(to_box, amount, "transfer", f"تحويل من {from_box}", date=transfer_date,
                   transfer=t)
    return t


@transaction.atomic
def collect_shipping(invoice, to_box, user=None):
    """فاتورة "شحن بمقابل": شركة الشحن سلّمت الفلوس ← تحويل من عهدة الشحن للخزنة اللي استلمت (مربوط بالفاتورة،
    فإلغاء الفاتورة بعدها بيسحب الفلوس من الخزنة دي)"""
    from .models import SaleInvoice
    inv = SaleInvoice.objects.select_for_update().get(pk=invoice.pk)
    plan = inv.payment_plan or []
    line = next((p for p in plan if p.get("shipping")), None)
    if line is None or not inv.is_confirmed or inv.is_cancelled:
        raise ValidationError("الفاتورة دي مش شحن بمقابل مؤكدة")
    if line.get("collected"):
        raise ValidationError("الفاتورة دي اتحصّلت قبل كده")
    if to_box is None or to_box.method == "shipping":
        raise ValidationError("اختار الخزنة اللي الفلوس دخلتها")
    ship_box = CashBox.objects.get(pk=line["box"])
    amount = sum((e.amount for e in CashEntry.objects.filter(invoice=inv, box=ship_box, kind="sale")), ZERO)
    t = create_transfer(ship_box, to_box, amount, note=f"تحصيل شحن فاتورة بيع #{inv.pk}", user=user)
    t.entries.update(invoice=inv, customer=inv.customer)
    line["collected"] = {"box": to_box.pk, "name": to_box.name, "date": f"{timezone.localdate():%d/%m/%Y}",
                         "by": getattr(user, "username", "")}
    inv.payment_plan = plan
    inv.save(update_fields=["payment_plan"])
    return amount


def box_rows():
    return [{"box": b, "balance": b.balance} for b in CashBox.objects.filter(is_active=True)]


def shipping_pending(limit_days=365):
    """فواتير "شحن بمقابل" اللي فلوسها لسه عند شركة الشحن (ما اتدسش "تم التحصيل")"""
    from datetime import timedelta
    from .models import SaleInvoice
    since = timezone.localdate() - timedelta(days=limit_days)
    out = []
    for inv in (SaleInvoice.objects.filter(is_confirmed=True, is_cancelled=False, date__gte=since)
                .exclude(payment_plan=[]).select_related("customer").order_by("date", "id")):
        line = next((p for p in inv.payment_plan or [] if p.get("shipping")), None)
        if line and not line.get("collected"):
            out.append({"invoice": inv, "amount": Decimal(str(line.get("amount") or "0")), "box": line.get("name", "")})
    return out


def shipping_outstanding():
    """الفلوس اللي شركة الشحن لسه متحصلتش منها"""
    box = CashBox.objects.filter(method="shipping", is_active=True).first()
    return box.balance if box else ZERO


def daily_close(day):
    """تقفيل اليوم: الحركات (من غير التحويلات الداخلية) مجمعة بطريقة الدفع وبالشخص المسؤول، وبكل خزنة"""
    entries = (CashEntry.objects.filter(date=day).select_related("box"))
    flows = entries.exclude(kind="transfer")

    by_method = {}
    by_holder = {}
    for e in flows:
        m = e.box.get_method_display()
        by_method[m] = by_method.get(m, ZERO) + e.amount
        h = e.box.holder or "—"
        by_holder.setdefault(h, {})
        by_holder[h][m] = by_holder[h].get(m, ZERO) + e.amount

    by_box = {}
    for e in entries:
        row = by_box.setdefault(e.box.pk, {"box": e.box, "in": ZERO, "out": ZERO, "transfers": ZERO})
        if e.kind == "transfer":
            row["transfers"] += e.amount
        elif e.amount >= 0:
            row["in"] += e.amount
        else:
            row["out"] += e.amount

    return {
        "day": day,
        "by_method": sorted(by_method.items()),
        "by_holder": sorted(by_holder.items()),
        "by_box": sorted(by_box.values(), key=lambda r: r["box"].pk),
        "net": sum((e.amount for e in flows), ZERO),
        "shipping_outstanding": shipping_outstanding(),
    }


def commission_report(year, month):
    """العمولة: بتتحسب على الفلوس المحصّلة في الشهر (كاش + تحصيلات الآجل + أونلاين المتحصّل).
    النسبة واحدة لكل البائعين، وبتختلف حسب نوع الفاتورة. مباشر ملوش عمولة."""
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1)
    rates = {r.channel: r.rate for r in CommissionRate.objects.all()}

    collected = {}  # seller_id -> {channel: amount}
    names = {}

    def add(seller, channel, amount):
        key = seller.pk if seller else None
        names[key] = seller.name if seller else "بدون بائع"
        collected.setdefault(key, {})
        collected[key][channel] = collected[key].get(channel, ZERO) + amount

    for inv in (SaleInvoice.objects.filter(is_confirmed=True, payment_type="cash",
                                           date__gte=start, date__lt=end)
                .select_related("seller").prefetch_related("items")):
        add(inv.seller, inv.channel, inv.total)

    for p in (Payment.objects.filter(invoice__isnull=False, date__gte=start, date__lt=end,
                                     invoice__is_confirmed=True)
              .select_related("invoice__seller")):
        add(p.invoice.seller, p.invoice.channel, p.amount)

    for o in (OnlineOrder.objects.filter(status=OnlineOrder.COLLECTED,
                                         status_at__date__gte=start, status_at__date__lt=end)
              .select_related("seller").prefetch_related("items")):
        add(o.seller, "online", o.total_to_collect)

    rows = []
    for key, by_channel in collected.items():
        seller = Seller.objects.filter(pk=key).first() if key else None
        if seller and not seller.is_commissionable:
            commission_on = {}
        else:
            commission_on = by_channel
        commission = sum((amt * Decimal(rates.get(ch, 0)) / Decimal(100)
                          for ch, amt in commission_on.items()), ZERO)
        rows.append({
            "seller": names[key],
            "commissionable": bool(seller is None or seller.is_commissionable),
            "retail": by_channel.get("retail", ZERO),
            "wholesale": by_channel.get("wholesale", ZERO),
            "online": by_channel.get("online", ZERO),
            "total": sum(by_channel.values(), ZERO),
            "commission": commission,
        })
    rows.sort(key=lambda r: (-r["total"], r["seller"]))
    return {"start": start, "end": end, "rates": rates, "rows": rows,
            "grand_commission": sum((r["commission"] for r in rows), ZERO)}


def cheque_from_post(data, box, prefix="cheque_"):
    """بيانات الشيك من فورم (cheque_no / cheque_date / cheque_bank) لو الخزنة شيكات، وإلا None"""
    from .models import cheque_info
    if box is None or box.method != "cheque":
        return None
    return cheque_info(data.get(prefix + "no"), data.get(prefix + "date"), data.get(prefix + "bank"))


def cheques_due(days=5, today=None):
    """الشيكات اللي لسه ما اتصرفتش وتاريخها خلال days يوم (أو عدّى)"""
    from datetime import timedelta
    from .models import Cheque
    today = today or timezone.localdate()
    return Cheque.objects.filter(status=Cheque.PENDING, due_date__lte=today + timedelta(days=days)).select_related(
        "customer", "supplier")


def cheque_alerts(today=None):
    """تنبيه تليجرام قبل الاستحقاق بـ 5 أيام (مرة واحدة لكل شيك). بيرجّع عدد الشيكات"""
    from .notify import fmt, log_event
    rows = list(cheques_due(5, today).filter(alerted=False))
    if not rows:
        return 0
    today = today or timezone.localdate()
    lines = ["🧾 شيكات قرب ميعادها (خلال 5 أيام):"]
    for c in rows:
        left = (c.due_date - today).days
        when = "النهارده" if left == 0 else (f"عدّى {-left} يوم" if left < 0 else f"بعد {left} يوم")
        lines.append(f"{'⬅️ وارد من' if c.direction == 'in' else '➡️ صادر لـ'} {c.party or '—'}: {fmt(c.amount)} — "
                     f"شيك {c.number} {c.bank} — {c.due_date:%d/%m} ({when})")
    log_event("\n".join(lines), audience="accountant")
    type(rows[0]).objects.filter(pk__in=[c.pk for c in rows]).update(alerted=True)
    return len(rows)


def split_plan(raw, box_error="اختار الخزنة لكل طريقة"):
    """سطور "أكتر من طريقة" (JSON من pay_split.js) ← [{"box", "name", "amount", "cheque"?}] بعد التحقق.
    سطر على خزنة شيكات لازم بيانات الشيك. بيرمي ValidationError."""
    import json
    from decimal import InvalidOperation
    from .models import cheque_info
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        rows = []
    plan = []
    for r in rows if isinstance(rows, list) else []:
        try:
            amount = Decimal(str(r.get("amount") or "0"))
        except (InvalidOperation, AttributeError):
            amount = ZERO
        if amount <= 0:
            continue
        box = CashBox.objects.filter(pk=r.get("box") or 0, is_active=True).exclude(method="shipping").first()
        if box is None:
            raise ValidationError(box_error)
        line = {"box": box.pk, "name": box.name, "amount": str(amount)}
        if box.method == "cheque":
            c = r.get("cheque") or {}
            line["cheque"] = cheque_info(c.get("no"), c.get("date"), c.get("bank"))
        plan.append(line)
    return plan


def split_initial(plan):
    """القيمة الأولية لجدول "أكتر من طريقة" من خطة متسجلة"""
    import json
    return json.dumps([{k: p[k] for k in ("box", "amount", "cheque") if k in p}
                       for p in plan or [] if p.get("box") != "account"])


def cheque_box_ids():
    return list(CashBox.objects.filter(is_active=True, method="cheque").values_list("pk", flat=True))
