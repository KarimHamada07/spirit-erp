"""استيراد حساب مورد/مصنع قديم (قبل السيستم) من شيت Excel بالتفصيل.

شكل الشيت (أول صف عناوين): التاريخ | كود الصنف | اسم الصنف | عدد | السعر | الاجمالي | الدفعات | ملاحظات
- سطر فيه كود صنف = بضاعة استلمناها من المورد.
- سطر من غير كود وفيه "الدفعات" = دفعة. **الدفعات مش بتتسجل من هنا** (بتنزل من شيت حركة الخزنة عشان
  ماتتسجلش مرتين)، بس بتظهر في المعاينة للمعلومة.

اللي بيحصل:
- المورد بيتكوّد لو مش متكوّد (بالاسم).
- الصنف اللي مش متكوّد بيتكوّد بالكود والاسم (تصنيف تريكو لو الاسم فيه تريكو)، وتكلفته = سعر الشراء.
- البضاعة: فاتورة توريد لكل يوم بتاريخها، والكمية **بتدخل المخزن** بسعر الشراء كتكلفة (متوسط مرجّح)، على مقاس
  "مجمّع" لأن الشيت مالوش مقاس ولا لون (الجرد بعد كده بيوزّعها على المقاسات والألوان).
- `remove_history(supplier)` بيمسح اللي اتسجل (ولو كان دخل المخزن بيطلّعه) عشان يترفع تاني.
"""
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

HISTORY_TAG = "تاريخ قديم قبل السيستم"
IN_STOCK_TAG = "دخل المخزن"
ARCHIVE_BOX = "دفعات قبل السيستم"
LUMP_SIZE = "مجمّع"
HEADERS = ["التاريخ", "كود الصنف", "اسم الصنف", "عدد", "السعر", "الاجمالي", "الدفعات", "ملاحظات"]


def _norm(s):
    return " ".join(str(s or "").replace("ـ", "").split()).replace("إ", "ا").replace("أ", "ا").replace("ى", "ي")


def _dec(v, label, row):
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ValidationError(f"سطر {row}: {label} مش رقم ({v})")


def _date(v, row):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date()
        except (TypeError, ValueError):
            pass
    raise ValidationError(f"سطر {row}: التاريخ مش مظبوط ({v})")


def parse(fileobj):
    """بيقرا الشيت ويرجّع {goods: [...], payments: [...], totals, errors}. مابيكتبش حاجة."""
    from openpyxl import load_workbook
    try:
        ws = load_workbook(fileobj, data_only=True, read_only=True).active
    except Exception:
        raise ValidationError("الملف مش Excel (xlsx) سليم")
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ValidationError("الملف فاضي")
    head = [_norm(h) for h in rows[0]]
    want = [_norm(h) for h in HEADERS]
    if head[:len(want)] != want:
        raise ValidationError("أعمدة الشيت لازم تبقى بالترتيب ده: " + " | ".join(HEADERS))
    goods, payments, errors = [], [], []
    for i, r in enumerate(rows[1:], 2):
        r = list(r) + [None] * (8 - len(r))
        if not any(v not in (None, "") for v in r[:8]):
            continue
        try:
            d = _date(r[0], i)
            code = str(r[1] or "").strip()
            if code:
                qty = _dec(r[3], "العدد", i)
                price = _dec(r[4], "السعر", i)
                total = _dec(r[5], "الإجمالي", i)
                if not qty or qty <= 0 or qty != qty.to_integral_value():
                    raise ValidationError(f"سطر {i}: العدد لازم يبقى رقم صحيح أكبر من صفر")
                if price is None:
                    if not total:
                        raise ValidationError(f"سطر {i}: مفيش سعر ولا إجمالي")
                    price = (total / qty).quantize(Decimal("0.01"))
                if total is not None and abs(qty * price - total) > Decimal("1"):
                    raise ValidationError(f"سطر {i}: العدد × السعر ({qty * price:,.2f}) مش بيساوي الإجمالي ({total:,.2f})")
                goods.append({"row": i, "date": d.isoformat(), "code": code, "name": str(r[2] or "").strip(),
                              "qty": int(qty), "price": str(price)})
            else:
                amount = _dec(r[6], "الدفعة", i)
                if not amount or amount <= 0:
                    raise ValidationError(f"سطر {i}: مفيش كود صنف ولا مبلغ دفعة")
                payments.append({"row": i, "date": d.isoformat(), "amount": str(amount),
                                 "note": str(r[7] or r[2] or "").strip()[:150]})
        except ValidationError as e:
            errors.extend(e.messages)
    if not goods and not payments and not errors:
        errors.append("مفيش بيانات في الشيت")
    goods_total = sum((Decimal(g["price"]) * g["qty"] for g in goods), Decimal(0))
    paid = sum((Decimal(p["amount"]) for p in payments), Decimal(0))
    return {"goods": goods, "payments": payments, "errors": errors,
            "totals": {"goods": str(goods_total), "pieces": sum(g["qty"] for g in goods), "paid": str(paid),
                       "balance": str(goods_total - paid), "days": len({g["date"] for g in goods}),
                       "codes": len({g["code"].upper() for g in goods})}}


def find_supplier(name):
    from .models import Supplier
    key = _norm(name)
    return next((s for s in Supplier.objects.all() if _norm(s.name) == key), None)


def new_codes(data):
    from .models import ClothingModel
    codes = OrderedDict()
    for g in data["goods"]:
        codes.setdefault(g["code"].upper(), g["name"])
    have = {c.upper() for c in ClothingModel.objects.values_list("code", flat=True)}
    return [(c, n) for c, n in codes.items() if c not in have]


@transaction.atomic
def apply(data, supplier_name, user=None):
    """بيسجّل البضاعة (فواتير توريد بتاريخها + المخزن + التكلفة). بيرجّع (المورد، عدد الفواتير، الأصناف الجديدة)"""
    from .models import ClothingModel, PurchaseInvoice, PurchaseItem, Supplier, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الشيت فيه أخطاء، صلّحها الأول")
    if not data.get("goods"):
        raise ValidationError("الشيت مافيهوش بضاعة")
    name = " ".join((supplier_name or "").split())
    if not name:
        raise ValidationError("اكتب اسم المورد/المصنع")
    supplier = find_supplier(name) or Supplier.objects.create(name=name[:100])
    if PurchaseInvoice.objects.filter(supplier=supplier, notes__startswith=HISTORY_TAG).exists():
        raise ValidationError(f"التاريخ القديم للمورد {supplier.name} اتسجّل قبل كده. امسحه الأول من نفس الصفحة "
                              "وبعدين ارفعه تاني")
    created_codes = []
    with muted():
        models = {}
        for code, item_name in new_codes(data):
            cat = "knitwear" if "تريكو" in item_name else ""
            models[code] = ClothingModel.objects.create(code=code, name=(item_name or code)[:100], category=cat)
            created_codes.append(code)
        variants, last_cost = {}, {}

        def variant_for(code):
            if code not in variants:
                m = models.get(code) or ClothingModel.objects.get(code__iexact=code)
                variants[code] = Variant.objects.get_or_create(model=m, size=LUMP_SIZE, color="")[0]
            return variants[code]

        by_day = OrderedDict()
        for g in sorted(data["goods"], key=lambda x: (x["date"], x["row"])):
            by_day.setdefault(g["date"], []).append(g)
        for day, lines in by_day.items():
            inv = PurchaseInvoice.objects.create(supplier=supplier, date=date.fromisoformat(day),
                                                 notes=f"{HISTORY_TAG} (من شيت المصنع) — {IN_STOCK_TAG}")
            for g in lines:
                code, cost = g["code"].upper(), Decimal(g["price"])
                v = Variant.objects.select_for_update().get(pk=variant_for(code).pk)
                PurchaseItem.objects.create(invoice=inv, variant=v, quantity=g["qty"], unit_cost=cost)
                v.add_stock(g["qty"], cost)                    # المخزن + متوسط التكلفة
                v.save(update_fields=["quantity", "avg_cost"])
                last_cost[v.model_id] = cost
            # مؤكدة من غير confirm() (اللي بيطلب سعر بيع لكل صنف): المخزن اتحدث فوق
            PurchaseInvoice.objects.filter(pk=inv.pk).update(is_confirmed=True, receipt_status="ok")
        for model_id, cost in last_cost.items():               # تكلفة الصنف = آخر سعر شراء، والصنف بيتربط بمورده
            ClothingModel.objects.filter(pk=model_id).update(unit_cost=cost)
            ClothingModel.objects.filter(pk=model_id, supplier__isnull=True).update(supplier=supplier)
    return supplier, len(by_day), created_codes


def history_suppliers():
    """الموردين اللي ليهم تاريخ قديم متسجل: [(المورد، عدد الفواتير)]"""
    from django.db.models import Count

    from .models import Supplier
    return list(Supplier.objects.filter(purchaseinvoice__notes__startswith=HISTORY_TAG)
                .annotate(n=Count("purchaseinvoice")).order_by("name"))


@transaction.atomic
def remove_history(supplier):
    """بيمسح التاريخ القديم للمورد: الفواتير (ولو دخلت المخزن بيطلّعها) والدفعات القديمة. بيرجّع (فواتير، قطع، دفعات)"""
    from .models import CashBox, PurchaseInvoice, SupplierPayment, Variant
    from .notify import muted
    invoices = list(PurchaseInvoice.objects.filter(supplier=supplier, notes__startswith=HISTORY_TAG)
                    .prefetch_related("items"))
    pieces = 0
    with muted():
        for inv in invoices:
            if IN_STOCK_TAG in inv.notes:
                for it in inv.items.all():
                    v = Variant.objects.select_for_update().get(pk=it.variant_id)
                    v.quantity -= it.quantity
                    v.save(update_fields=["quantity"])
                    pieces += it.quantity
            inv.delete()
        box = CashBox.objects.filter(name=ARCHIVE_BOX).first()
        n_pay = 0
        if box:
            n_pay, _ = SupplierPayment.objects.filter(supplier=supplier, box=box).delete()
    return len(invoices), pieces, n_pay


# ---------------------------------------------------------------- حساب عميل قديم (نفس شكل الشيت)
def find_customer(name):
    from .models import Customer
    key = _norm(name)
    return next((c for c in Customer.objects.all() if _norm(c.name) == key), None)


@transaction.atomic
def apply_customer(data, customer_name, user=None):
    """فواتير بيع آجل لكل يوم بتاريخها (البضاعة بتتخصم من المخزن والمكسب من تكلفة الصنف).
    الدفعات مش بتتسجل من هنا (بتنزل من شيت الخزنة). بيرجّع (العميل، عدد الفواتير، الأصناف الجديدة، أصناف رصيدها طلع بالسالب)"""
    from .models import ClothingModel, Customer, SaleInvoice, SaleItem, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الشيت فيه أخطاء، صلّحها الأول")
    if not data.get("goods"):
        raise ValidationError("الشيت مافيهوش بضاعة")
    name = " ".join((customer_name or "").split())
    if not name:
        raise ValidationError("اكتب اسم العميل")
    customer = find_customer(name) or Customer.objects.create(name=name[:150], customer_type="credit")
    if SaleInvoice.objects.filter(customer=customer, notes__startswith=HISTORY_TAG).exists():
        raise ValidationError(f"الحساب القديم للعميل {customer.name} اتسجّل قبل كده. امسحه الأول من نفس الصفحة "
                              "وبعدين ارفعه تاني")
    created_codes, negative = [], set()
    with muted():
        models = {}
        for code, item_name in new_codes(data):
            cat = "knitwear" if "تريكو" in item_name else ""
            models[code] = ClothingModel.objects.create(code=code, name=(item_name or code)[:100], category=cat)
            created_codes.append(code)
        variants = {}

        def variant_for(code):
            if code not in variants:
                m = models.get(code) or ClothingModel.objects.get(code__iexact=code)
                variants[code] = Variant.objects.get_or_create(model=m, size=LUMP_SIZE, color="")[0]
            return variants[code]

        by_day = OrderedDict()
        for g in sorted(data["goods"], key=lambda x: (x["date"], x["row"])):
            by_day.setdefault(g["date"], []).append(g)
        for day, lines in by_day.items():
            inv = SaleInvoice.objects.create(customer=customer, seller=customer.seller, date=date.fromisoformat(day),
                                             payment_type="credit", channel="wholesale", created_by=user,
                                             notes=f"{HISTORY_TAG} (من كشف العميل) — {IN_STOCK_TAG}")
            total = Decimal(0)
            for g in lines:
                v = Variant.objects.select_for_update().get(pk=variant_for(g["code"].upper()).pk)
                price = Decimal(g["price"])
                SaleItem.objects.create(invoice=inv, variant=v, quantity=g["qty"], unit_price=price,
                                        unit_cost=v.cost_basis)
                v.quantity -= g["qty"]                         # خرجت من المخزن (ممكن تبقى بالسالب لحد الجرد)
                v.save(update_fields=["quantity"])
                if v.quantity < 0:
                    negative.add(v.model.code)
                total += price * g["qty"]
            # مؤكدة من غير confirm() (اللي بيرفض لو الرصيد مش كفاية): المخزن اتحدث فوق، والفاتورة كلها على الحساب
            SaleInvoice.objects.filter(pk=inv.pk).update(
                is_confirmed=True, account_amount=total,
                payment_plan=[{"box": "account", "amount": str(total)}])
    return customer, len(by_day), created_codes, sorted(negative)


def history_customers():
    from django.db.models import Count

    from .models import Customer
    return list(Customer.objects.filter(saleinvoice__notes__startswith=HISTORY_TAG)
                .annotate(n=Count("saleinvoice")).order_by("name"))


@transaction.atomic
def remove_customer_history(customer):
    """بيمسح الحساب القديم للعميل: الفواتير، والبضاعة بترجع المخزن. بيرجّع (فواتير، قطع)"""
    from .models import SaleInvoice, Variant
    from .notify import muted
    invoices = list(SaleInvoice.objects.filter(customer=customer, notes__startswith=HISTORY_TAG)
                    .prefetch_related("items"))
    pieces = 0
    with muted():
        for inv in invoices:
            for it in inv.items.all():
                v = Variant.objects.select_for_update().get(pk=it.variant_id)
                v.quantity += it.quantity
                v.save(update_fields=["quantity"])
                pieces += it.quantity
            inv.delete()
    return len(invoices), pieces
