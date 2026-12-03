"""استيراد حساب مورد/مصنع قديم (قبل السيستم) من شيت Excel بالتفصيل.

شكل الشيت (أول صف عناوين): التاريخ | كود الصنف | اسم الصنف | عدد | السعر | الاجمالي | الدفعات | ملاحظات
- سطر فيه كود صنف = بضاعة استلمناها من المورد.
- سطر من غير كود وفيه "الدفعات" = دفعة اتدفعتله (الملاحظات = نوعها: نقدي/تحويل/شيك/خيط...).

اللي بيحصل (التاريخ القديم مالوش دعوة بالمخزن ولا بالخزن):
- المورد بيتكوّد لو مش متكوّد (بالاسم).
- الصنف اللي مش متكوّد بيتكوّد بالكود والاسم (تصنيف تريكو لو الاسم فيه تريكو)، وبند الفاتورة بيتسجل على مقاس "مجمّع"
  لأن الشيت مالوش مقاس ولا لون.
- البضاعة: فاتورة توريد لكل يوم، متعلّمة مؤكدة من غير ما تدخل المخزن (المخزن بيتظبط بالجرد).
- الدفعات: سداد مورد على خزنة "دفعات قبل السيستم" (مقفولة) من غير حركة خزنة، فأرصدة الخزن مابتتأثرش.
كله بيظهر في كشف حساب المورد ورصيده.
"""
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

HISTORY_TAG = "تاريخ قديم قبل السيستم"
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
    """بيسجّل التاريخ كله. بيرجّع (المورد، عدد الفواتير، عدد الدفعات، الأصناف الجديدة)"""
    from .models import CashBox, ClothingModel, PurchaseInvoice, PurchaseItem, Supplier, SupplierPayment, Variant
    from .notify import muted
    if data.get("errors"):
        raise ValidationError("الشيت فيه أخطاء، صلّحها الأول")
    name = " ".join((supplier_name or "").split())
    if not name:
        raise ValidationError("اكتب اسم المورد/المصنع")
    supplier = find_supplier(name) or Supplier.objects.create(name=name[:100])
    if PurchaseInvoice.objects.filter(supplier=supplier, notes__startswith=HISTORY_TAG).exists():
        raise ValidationError(f"التاريخ القديم للمورد {supplier.name} اتسجّل قبل كده. لو عايز تعيده امسح القديم الأول")
    box, _ = CashBox.objects.get_or_create(name=ARCHIVE_BOX, defaults={"method": "cash", "is_active": False,
                                                                       "holder": "قبل السيستم"})
    created_codes = []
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
            inv = PurchaseInvoice.objects.create(supplier=supplier, date=date.fromisoformat(day),
                                                 notes=f"{HISTORY_TAG} (من شيت المصنع) — ما دخلش المخزن")
            for g in lines:
                PurchaseItem.objects.create(invoice=inv, variant=variant_for(g["code"].upper()), quantity=g["qty"],
                                            unit_cost=Decimal(g["price"]))
            # مؤكدة في الحساب بس: من غير confirm() عشان المخزن مايتغيرش
            PurchaseInvoice.objects.filter(pk=inv.pk).update(is_confirmed=True, receipt_status="ok")
        for p in data["payments"]:
            SupplierPayment.objects.create(supplier=supplier, box=box, amount=Decimal(p["amount"]),
                                           date=date.fromisoformat(p["date"]),
                                           notes=(p["note"] or "دفعة")[:150])
    return supplier, len(by_day), len(data["payments"]), created_codes
