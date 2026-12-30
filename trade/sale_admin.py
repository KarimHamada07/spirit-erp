"""فاتورة البيع في لوحة الإدارة.

- البنود: كود الصنف ← الاسم والتصنيف بيظهروا لوحدهم، واللون والمقاس اختيار، والكمية مش أكتر من الرصيد
  (بيظهر تحتها)، والسعر بيتحط لوحده من سعر البيع (قطاعي/جملة حسب القناة) وينفع يزيد بس، ما ينفعش يقل.
- البائع بيتاخد من العميل المكوّد عليه (مدير الحسابات بصلاحية change_customer_seller يقدر يغيّره). لو العميل مالوش بائع تختاره.
- ربحية الفاتورة بتظهر لمدير الحسابات بس (صلاحية approve_saleinvoice).
- من غير أيقونات (قلم، +، x، عين) جنب الاختيارات.
"""
import json
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from .exports import xlsx_response
from .models import CashBox, ClothingModel, Customer, SaleInvoice, SaleItem, Variant, cheque_info

# نوع الفاتورة (طريقة السداد) ← نوع الخزنة. "تسوية" = من رصيد العميل في الشركة (بيتخصم من حسابه)
PAY_METHODS = [("cash", "نقدي"), ("wallet", "محفظة"), ("instapay", "إنستاباي"), ("bank", "تحويل بنكي"),
               ("cheque", "شيك (برقم وتاريخ وبنك)"),
               ("shipping", "شحن بمقابل (عهدة على شركة الشحن)"), ("split", "أكتر من طريقة (كاش + تحويل + ...)"),
               ("credit", "آجل"), ("settle", "تسوية (من رصيد العميل)")]
SPLIT = "split"
BOX_METHODS = ["cash", "wallet", "instapay", "bank", "shipping", "cheque"]     # أنواع الخزن اللي بتتختار كعهدة
# آجل وتسوية الاتنين على حساب العميل ومن غير عهدة: الآجل = عليه يدفعه بعدين، والتسوية = من رصيد ليه عندنا
ACCOUNT_METHODS = {"credit": "آجل", "settle": "تسوية من رصيد العميل"}
SETTLE = "settle"


def plan_choice(inv):
    """(نوع الفاتورة، الخزنة) من طرق السداد المتسجلة على الفاتورة"""
    plan = inv.payment_plan or []
    boxes = [p for p in plan if p.get("box") != "account"]
    if len(boxes) > 1 or (boxes and len(plan) > len(boxes)):
        return SPLIT, None
    if plan and plan[0].get("box") == "account":
        return ("credit" if plan[0].get("name") == "آجل" else SETTLE), None
    if plan:
        box = CashBox.objects.filter(pk=plan[0].get("box")).first()
        return (box.method if box else "cash"), box
    return ("cash" if inv.payment_type == "cash" else "credit"), None

PROFIT_PERM = "trade.approve_saleinvoice"
MAX_DISCOUNT_PCT = Decimal("10")          # أقصى خصم لكل المستخدمين ما عدا مدير الحسابات


def can_big_discount(user):
    return user.is_superuser or user.has_perm(PROFIT_PERM)


def discount_error(user, gross, discount, percent=None):
    """رسالة لو الخصم أكتر من 10% ومش مدير الحسابات"""
    if can_big_discount(user) or not gross:
        return ""
    pct = percent if percent else (discount * 100 / gross)
    if pct > MAX_DISCOUNT_PCT:
        return f"أقصى خصم {MAX_DISCOUNT_PCT:.0f}% (الخصم ده {pct:.1f}%). خصم أكبر من مدير الحسابات بس"
    return ""


def customer_credit_balance(customer):
    """رصيد العميل اللي ليه عندنا (موجب = ليه)"""
    if customer is None:
        return Decimal("0")
    bal = Customer.objects.with_balance().get(pk=customer.pk).balance
    return max(Decimal("0"), -bal)


def can_see_profit(user):
    return user.is_superuser or user.has_perm(PROFIT_PERM)


def invoice_profit(inv):
    """ربح الفاتورة: المؤكدة بالتكلفة اللي اتثبتت، والمسودة تقديري بالتكلفة الحالية للصنف"""
    if inv.is_confirmed:
        return inv.profit
    items = inv.items.select_related("variant__model")
    gross = sum(((i.unit_price - i.variant.cost_basis) * i.quantity for i in items), Decimal("0"))
    return gross - inv.discount


def item_rows_data(cost=False):
    """الأصناف للـ JS بتاع البنود: {كود: {name, category, variants: [{size, color, qty, price, wprice}]}}.
    cost=True: السعر = التكلفة (لمرتجع المورد)."""
    data = {}
    for v in (Variant.objects.filter(model__is_active=True).select_related("model")
              .order_by("model__code", "size", "color")):
        m = data.setdefault(v.model.code, {"name": v.model.name, "category": v.model.get_category_display(),
                                           "variants": []})
        m["variants"].append({"size": v.size, "color": v.color, "qty": v.quantity,
                              "price": float(v.cost_basis if cost else v.sale_price),
                              "wprice": None if cost or not v.wholesale_price else float(v.wholesale_price)})
    return data


def _no_icons(formfield):
    """يشيل أيقونات الإضافة/التعديل/الحذف/العرض جنب الاختيار"""
    w = getattr(formfield, "widget", None) if formfield else None
    if w is not None and hasattr(w, "can_add_related"):
        w.can_add_related = w.can_change_related = w.can_delete_related = w.can_view_related = False
    return formfield


def _ro(placeholder=""):
    return forms.CharField(required=False, disabled=True, widget=forms.TextInput(
        attrs={"readonly": "readonly", "class": "si-ro", "tabindex": "-1", "placeholder": placeholder}))


class SaleItemForm(forms.ModelForm):
    PRICE = "unit_price"            # اسم خانة السعر في الموديل (المرتجعات بتستخدم نفس الفورم بخانة تانية)
    model_code = forms.ChoiceField(label="كود الصنف", required=True)
    item_name = _ro()
    color = forms.CharField(label="اللون", required=False, widget=forms.Select(attrs={"class": "si-color"}))
    size = forms.CharField(label="المقاس", required=False, widget=forms.Select(attrs={"class": "si-size"}))
    category = _ro()
    line_total = _ro()            # بيظهر في المرتجعات بس (لو اتكتب في fields بتاعة الـ inline)

    class Meta:
        model = SaleItem
        fields = ("quantity", "unit_price", "manual_color")
        labels = {"quantity": "الكمية", "unit_price": "سعر القطعة", "manual_color": "اللون (يدوي)"}
        widgets = {"manual_color": forms.TextInput(attrs={"class": "si-manual", "placeholder": "للمجمّع: اكتب اللون",
                                                          "maxlength": "30"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item_name"].label = "اسم الصنف"
        self.fields["category"].label = "التصنيف"
        self.fields["line_total"].label = "الإجمالي"
        codes = ClothingModel.objects.filter(is_active=True).order_by("code").values_list("code", "name")
        self.fields["model_code"].choices = [("", "— اختار الكود —")] + [(c, f"{c} — {n}") for c, n in codes]
        self.fields["model_code"].widget.attrs["class"] = "si-code"
        self.fields["quantity"].widget.attrs.update({"class": "si-qty", "min": "1"})
        if self.PRICE in self.fields:
            self.fields[self.PRICE].required = False
            self.fields[self.PRICE].widget.attrs.update({"class": "si-price", "step": "0.01"})
        v = self.current_variant()
        if v:
            m = v.model
            if m.code not in dict(self.fields["model_code"].choices):
                self.fields["model_code"].choices.append((m.code, f"{m.code} — {m.name}"))
            self.initial.update(model_code=m.code, item_name=m.name, color=v.color, size=v.size,
                                category=m.get_category_display())
            # القيمة الحالية لازم تبقى في القايمة عشان تظهر مختارة قبل ما الـ JS يشتغل
            self.fields["color"].widget.choices = [(v.color, v.color or "—")]
            self.fields["size"].widget.choices = [(v.size, v.size)]

    def current_variant(self):
        return self.instance.variant if self.instance.pk and self.instance.variant_id else None

    def clean(self):
        data = super().clean()
        code = data.get("model_code")
        if not code:
            return data
        qs = Variant.objects.filter(model__code=code, color=data.get("color") or "")
        if data.get("size"):
            qs = qs.filter(size=data["size"])
        variants = list(qs.select_related("model")[:2])
        if len(variants) != 1:
            raise ValidationError("اختار اللون والمقاس للصنف ده")
        self.picked_variant = variants[0]
        self.set_variant(variants[0])
        if "manual_color" in self.fields:
            from .history_import import LUMP_SIZE
            manual = (data.get("manual_color") or "").strip()
            if variants[0].size != LUMP_SIZE:
                manual = ""                     # اللون اليدوي للمقاس المجمّع بس
            elif not manual:
                self.add_error("manual_color", "اكتب اللون (الصنف ده مجمّع)")
            self.instance.manual_color = data["manual_color"] = manual
        return data

    def set_variant(self, v):
        self.instance.variant = v


class SaleItemFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        inv = self.instance
        if inv.pk and inv.is_confirmed:
            return
        channel = getattr(inv, "channel", "") or "retail"
        need = {}
        from .pos_views import SOURCE_NAMES, _available_for
        ids = [f.instance.variant_id for f in self.forms if getattr(f, "cleaned_data", None) and f.instance.variant_id]
        avail = _available_for(getattr(inv, "source", ""), ids)
        where = SOURCE_NAMES.get(getattr(inv, "source", ""), "")
        for form in self.forms:
            if not hasattr(form, "cleaned_data") or not form.cleaned_data or form.cleaned_data.get("DELETE"):
                continue
            v = form.instance.variant if form.instance.variant_id else None
            if v is None:
                continue
            floor = v.price_for(channel) or Decimal("0")
            price = form.cleaned_data.get("unit_price")
            if price is None:
                form.instance.unit_price = floor
                form.cleaned_data["unit_price"] = floor
            elif price < floor:
                form.add_error("unit_price", f"أقل سعر للصنف ده {floor:,.2f} (سعر فاتورة التوريد). ينفع تزوّد بس")
            qty = form.cleaned_data.get("quantity") or 0
            need[v.pk] = need.get(v.pk, 0) + qty
            have = avail.get(v.pk, 0) if avail is not None else v.quantity
            if need[v.pk] > have:
                form.add_error("quantity", f"الرصيد {where} {max(have, 0)} بس")
        gross = sum(((f.cleaned_data.get("quantity") or 0) * (f.cleaned_data.get("unit_price") or 0)
                     for f in self.forms if getattr(f, "cleaned_data", None) and not f.cleaned_data.get("DELETE")
                     and f.instance.variant_id), Decimal("0"))
        pct = getattr(inv, "discount_percent", None)
        disc = (gross * pct / 100).quantize(Decimal("0.01")) if pct else (inv.discount or Decimal("0"))
        user = getattr(inv, "_request_user", None)
        if user is not None:
            err = discount_error(user, gross, disc, pct)
            if err:
                raise ValidationError(err)
        if getattr(inv, "_pay_method", "") == SETTLE and inv.customer_id:
            credit = customer_credit_balance(inv.customer)
            net = gross - disc
            if net > credit:
                raise ValidationError(f"التسوية من رصيد العميل: رصيده عندنا {credit:,.2f} بس والفاتورة {net:,.2f}. "
                                      "قلّل الفاتورة أو اختار نوع تاني")


class SaleItemInline(admin.TabularInline):
    model = SaleItem
    form = SaleItemForm
    formset = SaleItemFormSet
    fields = ("model_code", "item_name", "color", "size", "manual_color", "category", "quantity", "unit_price")
    extra = 1

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))


class SaleInvoiceForm(forms.ModelForm):
    class Meta:
        model = SaleInvoice
        fields = "__all__"

    pay_method = forms.ChoiceField(label="نوع الفاتورة", choices=PAY_METHODS, initial="cash")
    pay_box = forms.ModelChoiceField(
        label="العهدة", required=False, queryset=CashBox.objects.none(), empty_label="— اختار العهدة —",
        help_text="الفلوس هتتسجل في الخزنة دي وقت التأكيد. مش بتظهر في الفاتورة المطبوعة")
    # "أكتر من طريقة": سطور [{"box": id, "amount": "..."}] بتتكتب من الجافاسكربت
    pay_split = forms.CharField(label="طرق الدفع", required=False, widget=forms.HiddenInput)
    # الدفع بشيك: لازم الرقم والتاريخ والبنك (بيتسجل في تقرير الشيكات وبيتنبه قبل استحقاقه)
    cheque_no = forms.CharField(label="رقم الشيك", required=False, max_length=40)
    cheque_date = forms.DateField(label="تاريخ استحقاق الشيك", required=False,
                                  widget=forms.DateInput(attrs={"type": "date"}))
    cheque_bank = forms.CharField(label="البنك", required=False, max_length=80)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "discount" in self.fields:
            self.fields["discount"].required = False      # فاضي = صفر (من غير نجمة)
        self.fields["pay_box"].queryset = CashBox.objects.filter(
            is_active=True, method__in=BOX_METHODS).order_by("method", "id")
        if self.instance.pk:
            method, box = plan_choice(self.instance)
            self.initial.setdefault("pay_method", method)
            if box:
                self.initial.setdefault("pay_box", box.pk)
                chq = (self.instance.payment_plan or [{}])[0].get("cheque") or {}
                self.initial.setdefault("cheque_no", chq.get("no", ""))
                self.initial.setdefault("cheque_date", chq.get("date", ""))
                self.initial.setdefault("cheque_bank", chq.get("bank", ""))
            if method == SPLIT:
                self.initial.setdefault("pay_split", json.dumps(
                    [{k: p[k] for k in ("box", "amount", "cheque") if k in p} for p in self.instance.payment_plan
                     if p.get("box") != "account"]))

    def clean_discount(self):
        return self.cleaned_data.get("discount") or Decimal("0")

    def clean(self):
        data = super().clean()
        customer = data.get("customer")
        user = getattr(self, "request_user", None)
        if customer and customer.seller_id and not (data.get("seller") and can_change_seller(user)):
            data["seller"] = customer.seller                # البائع المكوّد على العميل (مدير الحسابات يقدر يغيّره)
        if self.instance.pk and self.instance.is_confirmed:
            return data
        method, box = data.get("pay_method"), data.get("pay_box")
        self.instance._pay_method = method
        if method in ACCOUNT_METHODS:
            if not customer:
                self.add_error("customer", f"{ACCOUNT_METHODS[method]}: اختار العميل")
            elif method == "credit" and customer.customer_type == "cash":
                self.add_error("pay_method", f"{customer.name} عميل نقدي ومينفعش يتسجل عليه آجل")
            data["pay_box"] = None
            self.instance.payment_type = "credit"
        elif method == SPLIT:
            data["pay_box"] = None
            self.instance._split = lines = self._split_lines(data.get("pay_split"))
            if not lines:
                self.add_error("pay_method", "اكتب طرق الدفع والمبلغ لكل طريقة")
            self.instance.payment_type = "cash"
        elif method:
            if box is None:
                self.add_error("pay_box", "اختار العهدة اللي الفلوس هتدخلها")
            elif box.method != method:
                self.add_error("pay_box", f"{box.name} مش {dict(PAY_METHODS)[method]}")
            if method == "cheque":
                try:
                    self.instance._cheque = cheque_info(data.get("cheque_no"), data.get("cheque_date"),
                                                        data.get("cheque_bank"))
                except ValidationError as e:
                    self.add_error("cheque_no", e.messages[0])
            self.instance.payment_type = "cash"
        return data


    def _split_lines(self, raw):
        """سطور "أكتر من طريقة" بعد التحقق: [(خزنة، مبلغ، بيانات الشيك أو None)]"""
        try:
            rows = json.loads(raw or "[]")
        except ValueError:
            rows = []
        lines = []
        for r in rows if isinstance(rows, list) else []:
            try:
                amount = Decimal(str(r.get("amount") or "0"))
            except (InvalidOperation, AttributeError):
                amount = Decimal("0")
            if amount <= 0:
                continue
            box = CashBox.objects.filter(pk=r.get("box") or 0, is_active=True,
                                         method__in=BOX_METHODS).first()
            if box is None:
                self.add_error("pay_method", "اختار العهدة لكل طريقة دفع")
                continue
            chq = None
            if box.method == "cheque":
                c = r.get("cheque") or {}
                try:
                    chq = cheque_info(c.get("no"), c.get("date"), c.get("bank"))
                except ValidationError as e:
                    self.add_error("pay_method", e.messages[0])
                    continue
            lines.append((box, amount, chq))
        return lines


def can_change_seller(user):
    return bool(user and user.has_perm("trade.change_customer_seller"))


def shipping_line(inv):
    """سطر شركة الشحن في طرق السداد (شحن بمقابل) لو موجود"""
    for p in inv.payment_plan or []:
        if p.get("box") not in (None, "account") and p.get("shipping"):
            return p
    return None


def _export_sales(modeladmin, request, queryset):
    profit = can_see_profit(request.user)
    head = ["رقم", "التاريخ", "العميل", "النوع", "الحالة", "الإجمالي"] + (["الربح"] if profit else [])
    rows = [[i.pk, i.date, str(i.customer or ""), i.get_payment_type_display(),
             "مؤكدة" if i.is_confirmed else "مسودة", i.total] + ([i.profit] if profit else [])
            for i in queryset.select_related("customer").prefetch_related("items")]
    return xlsx_response([("فواتير البيع", head, rows)], "sale_invoices")


_export_sales.short_description = "تصدير الفواتير المحددة إلى Excel"


class PaidFilter(admin.SimpleListFilter):
    title = "السداد"
    parameter_name = "paid"

    def lookups(self, request, model_admin):
        return [("paid", "اتدفعت (نقدي/محفظة/إنستاباي/تحويل)"), ("settle", "على حساب العميل (آجل/تسوية)")]

    def queryset(self, request, queryset):
        if self.value() == "paid":
            return queryset.filter(payment_type="cash")
        if self.value() == "settle":
            return queryset.filter(payment_type="credit")
        return queryset


def confirm_sales(modeladmin, request, queryset):
    """التأكيد: بيخصم المخزن، وبيسجّل الفلوس في خزنة العهدة اللي اتختارت (التسوية بتتسجل على حساب العميل)"""
    from django.db import transaction
    from .treasury import record_sale_payments
    for inv in queryset:
        if inv.source == "warehouse" and not inv.is_confirmed:
            messages.error(request, f"{inv}: من المخزن — بتتأكد لما تتسلّم من \"فواتير من المخزن\"")
            continue
        try:
            with transaction.atomic():
                inv.confirm()
                allocations = []
                for p in inv.payment_plan or []:
                    if p.get("box") == "account":
                        continue
                    box = CashBox.objects.filter(pk=p.get("box")).first()
                    if box is None:
                        raise ValidationError("خزنة العهدة مش موجودة")
                    # سطر واحد = بصافي الفاتورة وقت التأكيد، وأكتر من طريقة = بمبلغ كل طريقة
                    single = len([x for x in inv.payment_plan if x.get("box") != "account"]) == 1 \
                        and inv.payment_type == "cash"
                    allocations.append((box, inv.total if single else Decimal(str(p.get("amount") or "0")),
                                        p.get("cheque")))
                if allocations or inv.payment_plan:
                    record_sale_payments(inv, allocations)
            where = "، ".join(a[0].name for a in allocations) or "حساب العميل"
            messages.success(request, f"تم تأكيد {inv} — الفلوس اتسجلت في: {where}")
        except ValidationError as e:
            messages.error(request, f"{inv}: {' '.join(e.messages)}")


confirm_sales.short_description = "تأكيد الفواتير المحددة (المخزن + الخزنة)"
confirm_sales.allowed_permissions = ("change",)


def cancel_sales(modeladmin, request, queryset):
    """إلغاء: الكمية بترجع للمخزن والفلوس بتتسحب من الخزن (لمدير الحسابات)"""
    from .models import cancel_sale_invoice
    if not can_big_discount(request.user):
        messages.error(request, "إلغاء الفواتير لمدير الحسابات بس")
        return
    for inv in queryset:
        try:
            cancel_sale_invoice(inv, request.user, "من لوحة الإدارة")
            messages.success(request, f"اتلغت {inv}: الكمية رجعت والفلوس اتسحبت من الخزن")
        except ValidationError as e:
            messages.error(request, f"{inv}: {' '.join(e.messages)}")


cancel_sales.short_description = "إلغاء الفواتير المحددة (ترجّع الكمية والفلوس)"
cancel_sales.allowed_permissions = ("change",)


class StatusFilter(admin.SimpleListFilter):
    title = "الحالة"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return [("draft", "مسودة"), ("pending", "مستنية موافقة"), ("done", "مؤكدة"), ("cancelled", "ملغية")]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "cancelled":
            return queryset.filter(is_cancelled=True)
        if v == "draft":
            return queryset.filter(is_confirmed=False, is_cancelled=False).exclude(approval="pending")
        if v == "pending":
            return queryset.filter(approval="pending")
        if v == "done":
            return queryset.filter(is_confirmed=True)
        return queryset


def make_admin(confirm_action):
    class SaleInvoiceAdmin(admin.ModelAdmin):
        form = SaleInvoiceForm
        change_form_template = "admin/trade/saleinvoice/change_form.html"
        list_filter = (StatusFilter, "channel", PaidFilter, "seller")
        search_fields = ("customer__name", "customer__phone", "=id")
        date_hierarchy = "date"
        inlines = [SaleItemInline]
        actions = [confirm_sales, cancel_sales, _export_sales]

        def has_delete_permission(self, request, obj=None):
            # الفاتورة المؤكدة أو الملغية مش بتتمسح (المسح مش بيرجّع الكمية ولا الفلوس): استخدم "إلغاء"
            if obj is not None and (obj.is_confirmed or obj.is_cancelled):
                return False
            return super().has_delete_permission(request, obj)

        def get_actions(self, request):
            actions = super().get_actions(request)
            actions.pop("delete_selected", None)        # المسح الجماعي ممكن يمسح مؤكدة من غير ما يرجّع حاجة
            return actions

        def get_list_display(self, request):
            cols = ["id", "customer", "date", "channel", "pay_col", "total"]
            if can_see_profit(request.user):
                cols.append("profit_col")
            return cols + ["is_confirmed"]

        @admin.display(description="نوع الفاتورة")
        def pay_col(self, obj):
            method, _box = plan_choice(obj)
            return dict(PAY_METHODS).get(method, "")

        @admin.display(description="الربح")
        def profit_col(self, obj):
            return f"{invoice_profit(obj):,.2f}" + ("" if obj.is_confirmed else " (تقديري)")

        @admin.display(description="ربحية الفاتورة")
        def profit_box(self, obj):
            if obj is None or not obj.pk:
                return "بتظهر بعد الحفظ"
            total, profit = obj.total, invoice_profit(obj)
            pct = f" ({profit * 100 / total:.1f}%)" if total else ""
            return f"{profit:,.2f}{pct}" + ("" if obj.is_confirmed else " — تقديري لحد ما الفاتورة تتأكد")

        @admin.display(description="تحصيل الشحن")
        def shipping_status(self, obj):
            line = shipping_line(obj) if obj else None
            if not line:
                return "—"
            if line.get("collected"):
                c = line["collected"]
                return format_html("✓ اتحصّلت من شركة الشحن في <b>{}</b> يوم {}", c.get("name", ""), c.get("date", ""))
            if not obj.is_confirmed:
                return "الفلوس هتتسجل عهدة على شركة الشحن وقت التأكيد، وبعدها يظهر زرار \"تم التحصيل\" هنا."
            if not getattr(self, "_can_collect", False):
                return format_html("عهدة على <b>{}</b> — لسه ما اتحصّلتش", line.get("name", ""))
            opts = format_html_join("", '<option value="{}">{}</option>', (
                (b.pk, b.name) for b in CashBox.objects.filter(is_active=True).exclude(method="shipping")))
            return format_html(
                '<div class="ship-collect">عهدة على <b>{}</b> ({}) — اتحصّلت في: '
                '<select name="collect_box" class="form-control" style="display:inline-block;width:auto">{}</select> '
                '<button type="submit" class="btn btn-success" formaction="{}" formnovalidate '
                'data-tip="الفلوس بتتنقل من عهدة شركة الشحن للخزنة اللي اخترتها">✓ تم التحصيل</button></div>',
                line.get("name", ""), line.get("amount", ""), opts,
                reverse("sale_shipping_collect", args=[obj.pk]))

        def get_readonly_fields(self, request, obj=None):
            self._can_collect = request.user.has_perm("trade.add_payment")
            ro = [] if request.user.has_perm("trade.change_invoice_date") else ["date"]
            ro += ["fulfillment", "shipping_status"]
            if can_see_profit(request.user):
                ro.append("profit_box")
            return ro

        def formfield_for_dbfield(self, db_field, request, **kwargs):
            return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))

        def get_form(self, request, obj=None, **kwargs):
            form = super().get_form(request, obj, **kwargs)
            form.request_user = request.user
            return form

        def save_form(self, request, form, change):
            obj = super().save_form(request, form, change)
            obj._request_user = request.user           # عشان حد الخصم في البنود
            return obj

        def save_model(self, request, obj, form, change):
            if obj.customer_id and obj.customer.seller_id and not (obj.seller_id and can_change_seller(request.user)):
                obj.seller_id = obj.customer.seller_id
            if not obj.created_by_id:
                obj.created_by = request.user          # عشان "فواتير من المخزن" والرسايل تروح للي عملها
            super().save_model(request, obj, form, change)

        def save_related(self, request, form, formsets, change):
            """بعد البنود: طريقة السداد بصافي الفاتورة (بتتسجل في الخزنة وقت التأكيد)"""
            super().save_related(request, form, formsets, change)
            inv = form.instance
            if inv.is_confirmed:
                return
            if inv.discount_percent:                       # خصم النسبة بيتحول مبلغ يبان في الفاتورة
                inv.apply_percent()
                inv.save(update_fields=["discount"])
            total = inv.total
            method = form.cleaned_data.get("pay_method")
            if method in ACCOUNT_METHODS:
                inv.payment_type, inv.account_amount = "credit", total
                inv.payment_plan = [{"box": "account", "name": ACCOUNT_METHODS[method], "amount": str(total)}]
            elif method == SPLIT:
                lines = getattr(inv, "_split", [])
                paid = sum((a for _b, a, _c in lines), Decimal("0"))
                inv.payment_plan = [{"box": b.pk, "name": b.name, "amount": str(a), **({"cheque": c} if c else {})}
                                    for b, a, c in lines]
                inv.payment_type, inv.account_amount = "cash", Decimal("0")
                if paid < total and inv.customer_id and inv.customer.customer_type != "cash":
                    rest = total - paid                     # الباقي آجل على حساب العميل
                    inv.payment_type, inv.account_amount = "credit", rest
                    inv.payment_plan.append({"box": "account", "name": "آجل", "amount": str(rest)})
                elif paid != total:
                    messages.warning(request, f"مجموع طرق الدفع ({paid:.2f}) مش مساوي صافي الفاتورة ({total:.2f}) "
                                              "— عدّلها قبل التأكيد")
                if paid > total:
                    messages.warning(request, f"مجموع طرق الدفع ({paid:.2f}) أكبر من صافي الفاتورة ({total:.2f})")
            else:
                box = form.cleaned_data.get("pay_box")
                inv.payment_type, inv.account_amount = "cash", Decimal("0")
                inv.payment_plan = [{"box": box.pk, "name": box.name, "amount": str(total)}] if box else []
                if box and box.method == "shipping":
                    inv.payment_plan[0]["shipping"] = True     # عهدة على شركة الشحن لحد ما تتحصّل
                if box and box.method == "cheque" and getattr(inv, "_cheque", None):
                    inv.payment_plan[0]["cheque"] = inv._cheque
            inv.save(update_fields=["payment_type", "account_amount", "payment_plan"])
            if inv.source == "warehouse" and inv.fulfillment in ("", "preparing"):
                from .fulfillment import open_request
                open_request(inv, request.user)              # طلب صرف للمخزن (بيتحدث لو البنود اتغيرت)

        def get_fields(self, request, obj=None):
            fields = [f for f in super().get_fields(request, obj)
                      if f not in ("profit_box", "pay_method", "pay_box", "pay_split", "payment_type",
                                   "shipping_status", "cheque_no", "cheque_date", "cheque_bank")]
            at = fields.index("date") + 1 if "date" in fields else 1
            fields[at:at] = (["pay_method", "pay_box", "cheque_no", "cheque_date", "cheque_bank", "pay_split"]
                             + (["shipping_status"] if obj else []))
            if can_see_profit(request.user):
                fields.append("profit_box")
            return fields

        def render_change_form(self, request, context, *args, **kwargs):
            data = item_rows_data()
            sellers = {c.pk: [c.seller_id, c.seller.name] for c in
                       Customer.objects.filter(seller__isnull=False).select_related("seller")}
            boxes = {b.pk: b.method for b in CashBox.objects.filter(is_active=True)}
            context["sale_admin_data"] = {"models": data, "sellers": sellers, "boxes": boxes,
                                          "box_names": {b.pk: b.name for b in CashBox.objects.filter(
                                              is_active=True, method__in=BOX_METHODS).exclude(method="shipping")},
                                          "cheque_boxes": list(CashBox.objects.filter(is_active=True, method="cheque")
                                                               .values_list("pk", flat=True)),
                                          "can_seller": can_change_seller(request.user)}
            return super().render_change_form(request, context, *args, **kwargs)

    return SaleInvoiceAdmin


__all__ = ["make_admin", "SaleItemInline", "can_see_profit", "messages"]
