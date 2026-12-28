"""مرتجع المورد ومرتجع العميل في لوحة الإدارة: البنود بكود الصنف زي فاتورة البيع.

- مرتجع المورد: كود الصنف ← الاسم والتصنيف، اللون والمقاس اختيار، الكمية (مش أكتر من الرصيد)، السعر
  (افتراضي = متوسط تكلفة الصنف)، والإجمالي.
- مرتجع العميل: تختار العميل ← فواتيره المؤكدة بس، والكود من أصناف الفاتورة، والسعر من الفاتورة
  (بعد نصيبه من خصمها)، والكمية مش أكتر من اللي لسه ينفع يرجع.
- زرار "طباعة" تحت "احفظ" في الاتنين.
"""
import json
from decimal import Decimal, InvalidOperation

from django import forms
from django.db.models import Sum
from django.forms.models import BaseInlineFormSet

from .models import CashBox, Customer, PurchaseReturnItem, SaleInvoice, SaleItem, SaleReturnItem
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
        if inv is None:
            inv = self._pick_invoice(doc)
            if inv is not None:
                doc.invoice = inv                  # الفاتورة الأصلية بتتحدد لوحدها من فواتير العميل
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            v = getattr(form, "picked_variant", None)
            if not data or data.get("DELETE") or v is None:
                continue
            if inv is None:
                form.add_error("model_code", "اختار العميل أو فاتورة البيع الأول" if not getattr(doc, "_customer", None)
                               else "الأصناف دي مش في فاتورة واحدة للعميل ده (أو اتردت كلها): اختار الفاتورة")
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


    def _pick_invoice(self, doc):
        """من غير فاتورة: أحدث فاتورة مؤكدة للعميل فيها كل الأصناف دي بالكميات المطلوبة"""
        customer = getattr(doc, "_customer", None)
        if customer is None:
            return None
        need = {}
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            v = getattr(form, "picked_variant", None)
            if data and not data.get("DELETE") and v is not None:
                need[v.pk] = need.get(v.pk, 0) + (data.get("quantity") or 0)
        if not need:
            return None
        for inv in SaleInvoice.objects.filter(customer=customer, is_confirmed=True).order_by("-date", "-id"):
            ok = True
            for vid, qty in need.items():
                left = sum(returnable(si, doc if doc.pk else None) for si in inv.items.filter(variant_id=vid))
                if left < qty:
                    ok = False
                    break
            if ok:
                return inv
        return None


class SaleReturnItemInline:
    form = SaleReturnItemForm
    formset = SaleReturnFormSet
    fields = ("model_code", "item_name", "category", "color", "size", "quantity", "price", "line_total")
    extra = 1


class SaleReturnForm(forms.ModelForm):
    customer = forms.ModelChoiceField(label="اسم العميل", required=False, queryset=Customer.objects.none(),
                                      empty_label="— كل العملاء —",
                                      help_text="اختار العميل عشان تظهر فواتيره بس")

    # رد الفلوس بأكتر من طريقة: [{"box": id, "amount": ...}] من الجافاسكربت (الباقي من حساب العميل لو آجل)
    refund_split = forms.CharField(label="رد الفلوس", required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = Customer.objects.order_by("name")
        self._post_init()
        if "invoice" in self.fields:
            self.fields["invoice"].required = False            # فاضي = بتتحدد من فواتير العميل
            self.fields["invoice"].help_text = "اختياري: سيبها فاضية وهتتحدد لوحدها من فواتير العميل"
        if "discount" in self.fields:
            self.fields["discount"].required = False           # فاضي = من غير خصم
        if self.instance.pk and not self.instance.is_confirmed and self.instance.refund_plan:
            self.initial.setdefault("refund_split", json.dumps(
                [{"box": p["box"], "amount": p["amount"]} for p in self.instance.refund_plan
                 if p.get("box") != "account"]))

    def clean_discount(self):
        return self.cleaned_data.get("discount") or Decimal("0")

    def clean_refund_split(self):
        try:
            rows = json.loads(self.cleaned_data.get("refund_split") or "[]")
        except ValueError:
            rows = []
        plan = []
        for r in rows if isinstance(rows, list) else []:
            try:
                amount = Decimal(str(r.get("amount") or "0"))
            except (InvalidOperation, AttributeError):
                amount = Decimal("0")
            if amount <= 0:
                continue
            box = CashBox.objects.filter(pk=r.get("box") or 0, is_active=True).exclude(method="shipping").first()
            if box is None:
                raise forms.ValidationError("اختار الخزنة لكل سطر في رد الفلوس")
            plan.append({"box": box.pk, "name": box.name, "amount": str(amount)})
        return plan

    def clean(self):
        data = super().clean()
        self.instance._customer = data.get("customer")
        if not data.get("invoice") and not data.get("customer"):
            self.add_error("customer", "اختار العميل (أو الفاتورة الأصلية)")
        return data

    def _post_init(self):
        if self.instance.pk and self.instance.invoice_id:
            self.initial.setdefault("customer", self.instance.invoice.customer_id)
        if "invoice" in self.fields:
            self.fields["invoice"].queryset = (SaleInvoice.objects.filter(is_confirmed=True)
                                               .select_related("customer").order_by("-id"))
            self.fields["invoice"].label_from_instance = (
                lambda i: f"#{i.pk} — {i.date:%d/%m/%Y} — {i.customer.name if i.customer_id else 'عميل نقدي'}")


def sale_return_data():
    """بيانات الفواتير المؤكدة للـ JS: العميل وأصناف كل فاتورة بسعرها بعد الخصم واللي لسه ينفع يرجع،
    و"customers" = كل أصناف العميل من كل فواتيره (للمرتجع من غير ما تختار فاتورة).
    كل الفواتير (حتى القديمة والمستوردة)، بكام query بس (من غير query لكل بند)."""
    lines = list(SaleItem.objects.filter(invoice__is_confirmed=True, invoice__is_cancelled=False)
                 .select_related("invoice", "variant__model").order_by("invoice_id", "id"))
    done = dict(SaleReturnItem.objects.filter(return_doc__is_confirmed=True, sale_item__in=[x.pk for x in lines])
                .values_list("sale_item").annotate(s=Sum("quantity")))
    gross = {}
    for si in lines:
        gross[si.invoice_id] = gross.get(si.invoice_id, ZERO) + si.quantity * si.unit_price
    invoices, items, customers = {}, {}, {}
    for si in lines:
        inv = si.invoice
        invoices.setdefault(inv.pk, inv.customer_id or 0)
        g = gross[inv.pk]
        ratio = (g - inv.discount) / g if g else Decimal("1")
        v = si.variant
        m = items.setdefault(inv.pk, {}).setdefault(v.model.code, {
            "name": v.model.name, "category": v.model.get_category_display(), "variants": []})
        left = si.quantity - done.get(si.pk, 0)
        price = float((si.unit_price * ratio).quantize(Decimal("0.01")))
        m["variants"].append({"size": v.size, "color": v.color, "qty": left, "price": price, "wprice": None})
        if inv.customer_id:                       # تجميع على العميل: الكمية = مجموع اللي ينفع يرجع، والسعر = آخر فاتورة
            cm = customers.setdefault(inv.customer_id, {}).setdefault(v.model.code, {
                "name": v.model.name, "category": v.model.get_category_display(), "variants": []})
            cv = next((x for x in cm["variants"] if x["size"] == v.size and x["color"] == v.color), None)
            if cv is None:
                cm["variants"].append({"size": v.size, "color": v.color, "qty": left, "price": price, "wprice": None})
            else:
                cv["qty"] += left
                cv["price"] = price
    return {"invoices": invoices, "items": items, "customers": customers}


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
