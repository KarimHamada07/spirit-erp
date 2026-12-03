"""مرتجع المورد ومرتجع العميل في لوحة الإدارة: البنود بكود الصنف زي فاتورة البيع.

- مرتجع المورد: كود الصنف ← الاسم والتصنيف، اللون والمقاس اختيار، الكمية (مش أكتر من الرصيد)، السعر
  (افتراضي = متوسط تكلفة الصنف)، والإجمالي.
- مرتجع العميل: تختار العميل ← فواتيره المؤكدة بس، والكود من أصناف الفاتورة، والسعر من الفاتورة
  (بعد نصيبه من خصمها)، والكمية مش أكتر من اللي لسه ينفع يرجع.
- زرار "طباعة" تحت "احفظ" في الاتنين.
"""
from decimal import Decimal

from django import forms
from django.db.models import Sum
from django.forms.models import BaseInlineFormSet

from .models import Customer, PurchaseReturnItem, SaleInvoice, SaleItem, SaleReturnItem
from .sale_admin import SaleItemForm, _no_icons, _ro

ZERO = Decimal("0")


# ---------------------------------------------------------------- مرتجع المورد
class PurchaseReturnItemForm(SaleItemForm):
    PRICE = "unit_cost"

    class Meta:
        model = PurchaseReturnItem
        fields = ("quantity", "unit_cost")
        labels = {"quantity": "الكمية", "unit_cost": "السعر"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.unit_cost is not None:
            self.initial["line_total"] = f"{self.instance.quantity * self.instance.unit_cost:,.2f}"


class PurchaseReturnFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if self.instance.pk and self.instance.is_confirmed:
            return
        need = {}
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE") or not form.instance.variant_id:
                continue
            v = form.instance.variant
            if data.get("unit_cost") is None:
                form.instance.unit_cost = form.cleaned_data["unit_cost"] = v.cost_basis
            need[v.pk] = need.get(v.pk, 0) + (data.get("quantity") or 0)
            if need[v.pk] > v.quantity:
                form.add_error("quantity", f"الرصيد {v.quantity} بس")


class PurchaseReturnItemInline:
    """بيتعمل في admin.py (عشان الـ admin.TabularInline)"""
    form = PurchaseReturnItemForm
    formset = PurchaseReturnFormSet
    fields = ("model_code", "item_name", "category", "color", "size", "quantity", "unit_cost", "line_total")
    extra = 1

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))


# ---------------------------------------------------------------- فاتورة التوريد
class PurchaseItemForm(SaleItemForm):
    """بند توريد بالكود: كود الصنف ← الاسم، واللون والمقاس اختيار، وسعر الشراء (افتراضي = تكلفة الصنف)"""
    PRICE = "unit_cost"

    class Meta:
        from .models import PurchaseItem
        model = PurchaseItem
        fields = ("quantity", "unit_cost", "sale_price", "wholesale_price")
        labels = {"quantity": "الكمية", "unit_cost": "سعر الشراء", "sale_price": "بيع قطاعي",
                  "wholesale_price": "بيع جملة"}


class PurchaseItemFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE") or not form.instance.variant_id:
                continue
            if data.get("unit_cost") is None:
                form.instance.unit_cost = form.cleaned_data["unit_cost"] = form.instance.variant.cost_basis


class PurchaseItemInline:
    form = PurchaseItemForm
    formset = PurchaseItemFormSet
    fields = ("model_code", "item_name", "color", "size", "quantity", "unit_cost", "sale_price", "wholesale_price")
    extra = 1


# ---------------------------------------------------------------- مرتجع العميل
def net_price(sale_item):
    return (sale_item.unit_price * sale_item.invoice.net_ratio).quantize(Decimal("0.01"))


def returnable(sale_item, exclude_doc=None):
    qs = SaleReturnItem.objects.filter(sale_item=sale_item, return_doc__is_confirmed=True)
    if exclude_doc is not None:
        qs = qs.exclude(return_doc=exclude_doc)
    return sale_item.quantity - (qs.aggregate(s=Sum("quantity"))["s"] or 0)


class SaleReturnItemForm(SaleItemForm):
    PRICE = "_none"
    price = _ro()

    class Meta:
        model = SaleReturnItem
        fields = ("quantity",)
        labels = {"quantity": "الكمية"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["price"].label = "السعر (من الفاتورة)"
        si = self.instance.sale_item if self.instance.pk and self.instance.sale_item_id else None
        if si:
            price = self.instance.unit_refund if self.instance.unit_refund else net_price(si)
            self.initial.update(price=f"{price:,.2f}", line_total=f"{price * self.instance.quantity:,.2f}")

    def current_variant(self):
        si = self.instance.sale_item if self.instance.pk and self.instance.sale_item_id else None
        return si.variant if si else None

    def set_variant(self, v):
        pass                      # البند بيتربط ببند الفاتورة في الـ formset (محتاج الفاتورة)


class SaleReturnFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        doc = self.instance
        if doc.pk and doc.is_confirmed:
            return
        inv = doc.invoice if doc.invoice_id else None
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            v = getattr(form, "picked_variant", None)
            if not data or data.get("DELETE") or v is None:
                continue
            if inv is None:
                form.add_error("model_code", "اختار فاتورة البيع الأول")
                continue
            lines = list(SaleItem.objects.filter(invoice=inv, variant=v).select_related("invoice").order_by("id"))
            if not lines:
                form.add_error("model_code", f"الصنف ده مش في فاتورة #{inv.pk}")
                continue
            qty = data.get("quantity") or 0
            line = next((si for si in lines if returnable(si, doc if doc.pk else None) >= qty), lines[0])
            left = returnable(line, doc if doc.pk else None)
            if qty > left:
                form.add_error("quantity", f"اللي لسه ينفع يرجع من الصنف ده {left} بس")
            form.instance.sale_item = line


class SaleReturnItemInline:
    form = SaleReturnItemForm
    formset = SaleReturnFormSet
    fields = ("model_code", "item_name", "category", "color", "size", "quantity", "price", "line_total")
    extra = 1


class SaleReturnForm(forms.ModelForm):
    customer = forms.ModelChoiceField(label="اسم العميل", required=False, queryset=Customer.objects.none(),
                                      empty_label="— كل العملاء —",
                                      help_text="اختار العميل عشان تظهر فواتيره بس")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = Customer.objects.order_by("name")
        if self.instance.pk and self.instance.invoice_id:
            self.initial.setdefault("customer", self.instance.invoice.customer_id)
        if "invoice" in self.fields:
            self.fields["invoice"].queryset = (SaleInvoice.objects.filter(is_confirmed=True)
                                               .select_related("customer").order_by("-id"))
            self.fields["invoice"].label_from_instance = (
                lambda i: f"#{i.pk} — {i.date:%d/%m/%Y} — {i.customer.name if i.customer_id else 'عميل نقدي'}")


def sale_return_data(days=400):
    """بيانات الفواتير المؤكدة للـ JS: العميل وأصناف كل فاتورة بسعرها بعد الخصم واللي لسه ينفع يرجع.
    كله بكام query بس (من غير query لكل بند)."""
    from datetime import timedelta
    from django.utils import timezone
    since = timezone.localdate() - timedelta(days=days)
    lines = list(SaleItem.objects.filter(invoice__is_confirmed=True, invoice__date__gte=since)
                 .select_related("invoice", "variant__model").order_by("invoice_id", "id"))
    done = dict(SaleReturnItem.objects.filter(return_doc__is_confirmed=True, sale_item__in=[x.pk for x in lines])
                .values_list("sale_item").annotate(s=Sum("quantity")))
    gross = {}
    for si in lines:
        gross[si.invoice_id] = gross.get(si.invoice_id, ZERO) + si.quantity * si.unit_price
    invoices, items = {}, {}
    for si in lines:
        inv = si.invoice
        invoices.setdefault(inv.pk, inv.customer_id or 0)
        g = gross[inv.pk]
        ratio = (g - inv.discount) / g if g else Decimal("1")
        v = si.variant
        m = items.setdefault(inv.pk, {}).setdefault(v.model.code, {
            "name": v.model.name, "category": v.model.get_category_display(), "variants": []})
        m["variants"].append({"size": v.size, "color": v.color, "qty": si.quantity - done.get(si.pk, 0),
                              "price": float((si.unit_price * ratio).quantize(Decimal("0.01"))), "wprice": None})
    return {"invoices": invoices, "items": items}


# ---------------------------------------------------------------- إذن الصرف (نقل بين المخازن)
class TransferItemForm(SaleItemForm):
    PRICE = "_none"

    class Meta:
        from .models import StockTransferItem
        model = StockTransferItem
        fields = ("quantity",)
        labels = {"quantity": "الكمية"}


class TransferItemInline:
    form = TransferItemForm
    fields = ("model_code", "item_name", "category", "color", "size", "quantity")
    extra = 3

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))


def warehouse_items_data():
    """{مخزن: {كود: {name, category, variants: [{size, color, qty(رصيده في المخزن ده), price}]}}} للـ JS"""
    from .models import Variant, Warehouse, level_map
    variants = list(Variant.objects.filter(model__is_active=True).select_related("model")
                    .order_by("model__code", "size", "color"))
    out = {}
    for w in Warehouse.objects.filter(is_active=True).exclude(kind=Warehouse.FABRIC):
        lv = level_map(w, [v.pk for v in variants])
        data = {}
        for v in variants:
            m = data.setdefault(v.model.code, {"name": v.model.name, "category": v.model.get_category_display(),
                                               "variants": []})
            m["variants"].append({"size": v.size, "color": v.color, "qty": lv.get(v.pk, 0), "price": 0, "wprice": None})
        out[w.pk] = data
    return out
