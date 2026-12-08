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


def same_name(a, b):
    """اسمين لنفس الشخص؟ (من غير مسافات وعلامات، وواحد جوه التاني)"""
    import re
    x, y = (re.sub(r"[\W_]+", "", _norm(s)) for s in (a, b))
    return bool(x and y) and (x in y or y in x)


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
def _supplier_payments(supplier, payments):
    """دفعات الشيت على حساب المورد بتاريخها ونوعها، على خزنة "دفعات قبل السيستم" المقفولة من غير حركة خزنة"""
    from .models import CashBox, SupplierPayment
    box, _ = CashBox.objects.get_or_create(name=ARCHIVE_BOX, defaults={"method": "cash", "is_active": False,
                                                                       "holder": "قبل السيستم"})
    for p in payments:
        SupplierPayment.objects.create(supplier=supplier, box=box, amount=Decimal(p["amount"]),
                                       date=date.fromisoformat(p["date"]), notes=(p["note"] or "دفعة")[:150])
    return len(payments)


def _customer_payments(customer, payments):
    """دفعات الشيت على حساب العميل بتاريخها، من غير خزنة (فلوس اتقبضت قبل السيستم)"""
    from .models import Payment
    methods = {"نقدي": "cash", "كاش": "cash", "تحويل": "transfer", "محفظه": "wallet", "انستاباي": "instapay"}
    for p in payments:
        note = p["note"] or "دفعة"
        method = next((m for k, m in methods.items() if k in _norm(note)), "other")
        Payment.objects.create(customer=customer, box=None, amount=Decimal(p["amount"]), method=method,
                               date=date.fromisoformat(p["date"]), notes=f"{note[:120]} — {HISTORY_TAG}")
    return len(payments)


def apply(data, supplier_name, user=None, with_payments=False):
    """بيسجّل البضاعة (فواتير توريد بتاريخها + المخزن + التكلفة). بيرجّع (المورد، عدد الفواتير، الأصناف الجديدة)"""
    from .models import ClothingModel, PurchaseInvoice, PurchaseItem, Supplier, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الشيت فيه أخطاء، صلّحها الأول")
    if not data.get("goods") and not (with_payments and data.get("payments")):
        raise ValidationError("الشيت مافيهوش بضاعة")
    name = " ".join((supplier_name or "").split())
    if not name:
        raise ValidationError("اكتب اسم المورد/المصنع")
    supplier = find_supplier(name) or Supplier.objects.create(name=name[:100])
    from .models import SupplierPayment
    if (PurchaseInvoice.objects.filter(supplier=supplier, notes__startswith=HISTORY_TAG).exists()
            or SupplierPayment.objects.filter(supplier=supplier, box__name=ARCHIVE_BOX).exists()):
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
        if with_payments:
            _supplier_payments(supplier, data["payments"])
    return supplier, len(by_day), created_codes


def history_suppliers():
    """الموردين اللي ليهم تاريخ قديم متسجل: [(المورد، عدد الفواتير)]"""
    from django.db.models import Count, Q

    from .models import Supplier
    return list(Supplier.objects.filter(Q(purchaseinvoice__notes__startswith=HISTORY_TAG)
                                        | Q(supplier_payments__box__name=ARCHIVE_BOX))
                .annotate(n=Count("purchaseinvoice", distinct=True)).order_by("name").distinct())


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
def apply_customer(data, customer_name, user=None, with_payments=False):
    """فواتير بيع آجل لكل يوم بتاريخها (البضاعة بتتخصم من المخزن والمكسب من تكلفة الصنف).
    الدفعات مش بتتسجل من هنا (بتنزل من شيت الخزنة). بيرجّع (العميل، عدد الفواتير، الأصناف الجديدة، أصناف رصيدها طلع بالسالب)"""
    from .models import ClothingModel, Customer, SaleInvoice, SaleItem, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الشيت فيه أخطاء، صلّحها الأول")
    if not data.get("goods") and not (with_payments and data.get("payments")):
        raise ValidationError("الشيت مافيهوش بضاعة")
    name = " ".join((customer_name or "").split())
    if not name:
        raise ValidationError("اكتب اسم العميل")
    customer = find_customer(name) or Customer.objects.create(name=name[:150], customer_type="credit")
    from .models import Payment
    if (SaleInvoice.objects.filter(customer=customer, notes__startswith=HISTORY_TAG).exists()
            or Payment.objects.filter(customer=customer, notes__endswith=HISTORY_TAG).exists()):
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
        if with_payments:
            _customer_payments(customer, data["payments"])
    return customer, len(by_day), created_codes, sorted(negative)


def history_customers():
    from django.db.models import Count, Q

    from .models import Customer
    return list(Customer.objects.filter(Q(saleinvoice__notes__startswith=HISTORY_TAG)
                                        | Q(payments__notes__endswith=HISTORY_TAG))
                .annotate(n=Count("saleinvoice", distinct=True)).order_by("name").distinct())


@transaction.atomic
def remove_customer_history(customer):
    """بيمسح الحساب القديم للعميل: الفواتير (والبضاعة بترجع المخزن) ودفعات الشيت. بيرجّع (فواتير، قطع)"""
    from .models import Payment, SaleInvoice, Variant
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
        Payment.objects.filter(customer=customer, notes__endswith=HISTORY_TAG).delete()
    return len(invoices), pieces


# ---------------------------------------------------------------- فواتير بيع ورقية (شيت لكل فاتورة)
# الشكل: فوق "Client : اسم العميل" و"Invoice No. : رقم" و"Date : 3-11-2026"، وبعدين صف عناوين
# CODE | Discription | color | Qty | Price | Total (الكود والوصف ممكن يبقوا خلية مدموجة لكذا لون)،
# وتحت: "إجمالي الفاتورة"، "الخصم" (نسبة زي 0.1 أو مبلغ)، و"اجل"/"نقدي".
INVOICE_TAG = "فاتورة ورقية رقم"


def _after_colon(v):
    s = str(v or "")
    return s.split(":", 1)[1].strip() if ":" in s else ""


def _clean_name(s):
    s = " ".join(str(s or "").replace("\\", " ").split())
    for p in ("أ ", "ا ", "الحاج ", "م "):            # "أ\ هيثم" = أستاذ هيثم
        if s.startswith(p) and len(s) > len(p) + 2:
            s = s[len(p):]
    return s.strip()


# عناوين الأعمدة المقبولة (إنجليزي وعربي، والمقارنة بأول الكلمة من غير مسافات)
COLUMNS = {
    "code": ("code", "item code", "كود", "الكود", "كود الصنف"),
    "disc": ("discription", "description", "desc", "item", "product", "الصنف", "اسم الصنف", "البيان", "الوصف"),
    "color": ("color", "colour", "اللون", "لون"),
    "qty": ("qty", "quantity", "quantit", "pcs", "pieces", "عدد", "العدد", "الكمية", "كمية"),
    "price": ("price", "unit price", "سعر", "السعر", "سعر القطعة"),
}


def _head_key(text):
    t = _norm(text).lower().replace(".", "").strip()
    for key, names in COLUMNS.items():
        if any(t == n or t.startswith(n + " ") or (len(n) > 3 and t.startswith(n)) for n in names):
            return key
    return None


def _label_value(rows, keys):
    """قيمة خانة زي "Date : 3-11-2026" أو "التاريخ" وجنبها القيمة في الخلية اللي بعدها (نص أو تاريخ Excel)"""
    for i, r in enumerate(rows[:15]):
        for j, v in enumerate(r):
            t = _norm(v).lower()
            if v in (None, "") or not any(t.startswith(k) for k in keys):
                continue
            after = _after_colon(v)
            if after:
                return after
            for x in r[j + 1:]:                                   # القيمة في خلية جنبها
                if x not in (None, "", ":"):
                    return x
    return ""


def _parse_sheet(ws, label):
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    head = None
    for i, r in enumerate(rows):
        keys = [_head_key(v) for v in r]
        if "code" in keys and ("qty" in keys or "price" in keys):
            head = (i, keys)
            break
    if not head:
        return None                                            # الشيت ده مش فاتورة
    errors = []
    name = _clean_name(_label_value(rows, ("client", "customer", "العميل", "اسم العميل")))
    number = str(_label_value(rows, ("invoice", "inv no", "رقم الفاتورة", "فاتورة رقم")) or "").strip()
    if number.endswith(".0"):
        number = number[:-2]
    raw_date = _label_value(rows, ("date", "التاريخ", "تاريخ"))
    try:
        d = _date(raw_date, label)
    except ValidationError:
        d = None
        errors.append(f"{label}: التاريخ مش مظبوط ({raw_date or 'مش موجود'})")
    hi, keys = head
    col = {k: (keys.index(k) if k in keys else None) for k in COLUMNS}
    missing = [n for k, n in (("qty", "العدد/Qty"), ("price", "السعر/Price")) if col[k] is None]
    if missing:
        errors.append(f"{label}: عمود {' و'.join(missing)} مش موجود في صف العناوين")
        return {"label": label, "customer": name, "number": number, "date": "", "lines": [], "pieces": 0,
                "gross": "0", "discount": "0", "discount_pct": "", "net": "0", "pay": "credit", "errors": errors}
    lines, code, desc = [], "", ""
    for i in range(hi + 1, len(rows)):
        r = rows[i] + [None] * 10
        first = _norm(next((x for x in r[:3] if x not in (None, "")), "")).lower()
        if first.startswith(("اجمالي", "الخصم", "خصم", "total", "discount", "الصافي", "صافي")):
            break
        has_code = r[col["code"]] not in (None, "")
        if has_code:
            code = str(r[col["code"]]).strip()
            desc = str(r[col["disc"]] or "").strip() if col["disc"] is not None else ""
        qty, price = r[col["qty"]], r[col["price"]]
        if qty in (None, "") and price in (None, ""):
            continue
        color = r[col["color"]] if col["color"] is not None else None
        if not has_code and price in (None, "") and color in (None, ""):
            continue                                           # صف الإجمالي اللي تحت البنود
        if not code:
            errors.append(f"{label} سطر {i + 1}: مفيش كود صنف")
            continue
        try:
            q = _dec(qty, "العدد", i + 1)
            p = _dec(price, "السعر", i + 1)
            if not q or q <= 0 or q != q.to_integral_value() or p is None or p < 0:
                raise ValidationError(f"سطر {i + 1}: العدد أو السعر مش مظبوط")
        except ValidationError as e:
            errors.extend(f"{label} {m}" for m in e.messages)
            continue
        lines.append({"code": code, "name": desc, "color": str(r[col["color"]] or "").strip() if col["color"] is not None else "",
                      "qty": int(q), "price": str(p)})
    disc_pct, disc_amount, pay = None, None, "credit"
    for i, r in enumerate(rows):
        lead = next((j for j, x in enumerate(r[:3]) if x not in (None, "")), None)
        first = _norm(r[lead]).lower() if lead is not None else ""
        if first.startswith(("الخصم", "خصم", "discount")):
            nums = [v for v in r[lead + 1:] if isinstance(v, (int, float))]
            pct = next((v for v in nums if 0 < v < 1), None)
            if pct is not None:
                disc_pct = Decimal(str(pct * 100)).quantize(Decimal("0.01"))
            elif nums:
                disc_amount = Decimal(str(nums[0])).quantize(Decimal("0.01"))
        elif first in ("نقدي", "نقدى", "كاش"):
            pay = "cash"
    gross = sum((Decimal(l["price"]) * l["qty"] for l in lines), Decimal(0))
    discount = (gross * disc_pct / 100).quantize(Decimal("0.01")) if disc_pct else (disc_amount or Decimal(0))
    if not lines:
        errors.append(f"{label}: مفيش بنود")
    return {"label": label, "customer": name, "number": number, "date": d.isoformat() if d else "",
            "lines": lines, "pieces": sum(l["qty"] for l in lines), "gross": str(gross),
            "discount": str(discount), "discount_pct": str(disc_pct or ""), "net": str(gross - discount),
            "pay": pay, "errors": errors}


def parse_invoices(files):
    """كل شيت في كل ملف = فاتورة. بيرجّع {invoices: [...], errors: [...], totals}"""
    from openpyxl import load_workbook
    invoices, errors = [], []
    for f in files:
        fname = getattr(f, "name", "ملف")
        try:
            wb = load_workbook(f, data_only=True)
        except Exception:
            errors.append(f"{fname}: مش ملف Excel (xlsx) سليم")
            continue
        found = False
        for ws in wb.worksheets:
            lbl = f"{fname}" + (f" / {ws.title}" if len(wb.worksheets) > 1 else "")
            try:
                inv = _parse_sheet(ws, lbl)
            except Exception as e:                          # شكل غريب: رسالة واضحة بدل ما الصفحة تقع
                found = True
                errors.append(f"{lbl}: مقدرتش أقرا الفاتورة ({type(e).__name__}). ابعت الملف للمسؤول")
                continue
            if inv:
                found = True
                errors.extend(inv["errors"])
                invoices.append(inv)
        if not found:
            errors.append(f"{fname}: مفيش فيه فاتورة (لازم يبقى فيه صف عناوين فيه CODE والعدد Qty والسعر Price)")
    nums = [i["number"] for i in invoices if i["number"]]
    dup = sorted({n for n in nums if nums.count(n) > 1})
    if dup:
        errors.append("نفس رقم الفاتورة متكرر في الملفات: " + "، ".join(f"#{n}" for n in dup))
    return {"invoices": invoices, "errors": errors,
            "totals": {"count": len(invoices), "pieces": sum(i["pieces"] for i in invoices),
                       "net": str(sum((Decimal(i["net"]) for i in invoices), Decimal(0))),
                       "customers": len({_norm(i["customer"]) for i in invoices})}}


def invoice_codes(data):
    from .models import ClothingModel
    codes = OrderedDict()
    for inv in data["invoices"]:
        for l in inv["lines"]:
            codes.setdefault(l["code"].upper(), l["name"])
    have = {c.upper() for c in ClothingModel.objects.values_list("code", flat=True)}
    return [(c, n) for c, n in codes.items() if c not in have]


@transaction.atomic
def apply_invoices(data, user=None, customer=None):
    """بيسجّل الفواتير: فاتورة بيع جملة آجل على حساب العميل بخصمها، والبضاعة بتخرج من المخزن (على مقاس "مجمّع" باللون).
    customer = العميل المتكوّد اللي الفواتير كلها بتتسجل عليه (من غير ما يبص على الاسم المكتوب في الفاتورة).
    الفاتورة اللي اتسجلت قبل كده (نفس العميل ونفس الرقم) بتتخطى. بيرجّع (اتسجل، اتخطى، عملاء جداد، أصناف جديدة)"""
    from .models import ClothingModel, Customer, SaleInvoice, SaleItem, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الملفات فيها أخطاء، صلّحها الأول")
    done, skipped, new_customers, created_codes = [], [], [], []
    with muted():
        models = {}
        for code, item_name in invoice_codes(data):
            cat = "knitwear" if "تريكو" in item_name else ""
            models[code] = ClothingModel.objects.create(code=code, name=(item_name or code)[:100], category=cat)
            created_codes.append(code)
        chosen = customer
        for inv_data in sorted(data["invoices"], key=lambda x: (x["date"], x["number"])):
            customer = chosen or find_customer(inv_data["customer"])
            if customer is None:
                customer = Customer.objects.create(name=inv_data["customer"][:150], customer_type="credit")
                new_customers.append(customer.name)
            tag = f"{INVOICE_TAG} {inv_data['number']}".strip()
            if inv_data["number"] and SaleInvoice.objects.filter(customer=customer, notes__contains=tag + " ").exists():
                skipped.append(f"#{inv_data['number']} ({customer.name})")
                continue
            inv = SaleInvoice.objects.create(
                customer=customer, seller=customer.seller, date=date.fromisoformat(inv_data["date"]),
                payment_type="credit", channel="wholesale", created_by=user,
                discount=Decimal(inv_data["discount"]),
                discount_percent=Decimal(inv_data["discount_pct"]) if inv_data["discount_pct"] else None,
                notes=f"{HISTORY_TAG} — {tag} — {IN_STOCK_TAG}"
                      + (" — كانت نقدي (الفلوس من شيت الخزنة)" if inv_data["pay"] == "cash" else ""))
            for l in inv_data["lines"]:
                m = models.get(l["code"].upper()) or ClothingModel.objects.get(code__iexact=l["code"])
                v = Variant.objects.select_for_update().get_or_create(model=m, size=LUMP_SIZE, color=l["color"][:30])[0]
                SaleItem.objects.create(invoice=inv, variant=v, quantity=l["qty"], unit_price=Decimal(l["price"]),
                                        unit_cost=v.cost_basis)
                v.quantity -= l["qty"]
                v.save(update_fields=["quantity"])
            net = Decimal(inv_data["net"])
            SaleInvoice.objects.filter(pk=inv.pk).update(
                is_confirmed=True, account_amount=net, payment_plan=[{"box": "account", "amount": str(net)}])
            done.append(inv.pk)
    return done, skipped, new_customers, created_codes
