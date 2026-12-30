import json
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction

from .exports import xlsx_response
from .models import (AuditLog, CashBox, CashEntry, CashTransfer, Cheque, ClothingModel,
                     CommissionRate, CustodyDeposit, CustodySettlement, Customer,
                     Expense, OnlineOrder, OnlineOrderItem, Payment,
                     PurchaseInvoice, PurchaseItem, PurchaseReturn, PurchaseReturnItem,
                     SaleInvoice, SaleItem, SaleReturn, SaleReturnItem, Seller,
                     SupplierPayment, Supplier, Variant)
from .treasury import create_transfer
from .security import LockoutLoginForm

admin.site.login_form = LockoutLoginForm   # قفل بعد المحاولات الغلط (security.py)


class VariantInline(admin.TabularInline):
    model = Variant
    extra = 3
    readonly_fields = ("quantity", "avg_cost")


def _print_labels(modeladmin, request, queryset):
    from django.shortcuts import redirect
    from django.urls import reverse
    ids = ",".join(str(pk) for pk in queryset.values_list("pk", flat=True))
    return redirect(reverse("barcode_labels") + "?models=" + ids)


_print_labels.short_description = "طباعة ملصقات الباركود للموديلات المحددة"


def _purchase_labels(modeladmin, request, queryset):
    from django.shortcuts import redirect
    from django.urls import reverse
    ids = ",".join(str(pk) for pk in queryset.values_list("pk", flat=True))
    return redirect(reverse("barcode_labels") + "?purchase=" + ids)


_purchase_labels.short_description = "طباعة باركود لكل القطع اللي في الفواتير المحددة"


@admin.register(ClothingModel)
class ClothingModelAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "category", "supplier", "low_stock_level", "is_active")
    list_editable = ("category", "low_stock_level")
    list_filter = ("category", "supplier", "is_active")
    search_fields = ("name", "code")
    fieldsets = (("بيانات الموديل", {"fields": ("name", "code", "category", "supplier", "series_size", "notes", "description",
                                                "low_stock_level", "is_active")}),)
    inlines = [VariantInline]
    actions = [_print_labels]


def _can_set_stock(user):
    """تعديل كمية المخزن يدوي: مدير الحسابات (صلاحية تطبيق الجرد)"""
    return user.is_superuser or user.has_perm("trade.apply_stockcount")


class VariantStockForm(forms.ModelForm):
    set_quantity = forms.IntegerField(label="تعديل الكمية بالمخزن", required=False,
                                      help_text="اكتب الكمية الصح (ينفع بالسالب). فاضي = من غير تغيير")
    set_reason = forms.CharField(label="سبب التعديل", required=False, max_length=150)

    class Meta:
        model = Variant
        fields = "__all__"

    def clean(self):
        data = super().clean()
        new = data.get("set_quantity")
        if new is not None and self.instance.pk and new != self.instance.quantity and not data.get("set_reason"):
            self.add_error("set_reason", "اكتب سبب تعديل الكمية")
        return data


@admin.register(Variant)
class VariantAdmin(admin.ModelAdmin):
    list_display = ("model", "size", "color", "barcode", "quantity", "avg_cost", "sale_price", "wholesale_price")
    list_filter = ("model",)
    readonly_fields = ("quantity", "avg_cost")
    search_fields = ("barcode", "model__code", "model__name", "size", "color")

    def get_form(self, request, obj=None, **kwargs):
        if obj is not None and _can_set_stock(request.user):
            kwargs["form"] = VariantStockForm
        return super().get_form(request, obj, **kwargs)

    def get_fields(self, request, obj=None):
        fields = [f for f in super().get_fields(request, obj) if f not in ("set_quantity", "set_reason")]
        if obj is not None and _can_set_stock(request.user):
            i = fields.index("quantity") + 1 if "quantity" in fields else len(fields)
            fields[i:i] = ["set_quantity", "set_reason"]
        return fields

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        new = form.cleaned_data.get("set_quantity") if hasattr(form, "cleaned_data") else None
        if change and new is not None and _can_set_stock(request.user):
            v = Variant.objects.select_for_update().get(pk=obj.pk)
            if new != v.quantity:
                from .notify import log_event
                old = v.quantity
                obj.quantity = new
                log_event(f"📦 تعديل يدوي في المخزن: {v} من {old} لـ {new} ({new - old:+d})"
                          f"\nالسبب: {form.cleaned_data.get('set_reason')}", user=request.user, audience="accountant")
        super().save_model(request, obj, form, change)


from . import return_admin as _ret  # noqa: E402


class PurchaseItemInline(_ret.PurchaseItemInline, admin.TabularInline):
    model = PurchaseItem
    # عدّ المخزن (استلام التوريد) بيظهر للمحاسب جنب كمية الفاتورة عشان يشوف الفرق
    fields = _ret.PurchaseItemInline.fields + ("received_qty",)
    readonly_fields = ("received_qty",)


def _confirm(modeladmin, request, queryset):
    for inv in queryset:
        try:
            inv.confirm()
            messages.success(request, f"تم تأكيد {inv}")
        except ValidationError as e:
            messages.error(request, f"{inv}: {' '.join(e.messages)}")


_confirm.short_description = "تأكيد الفواتير المحددة (تحديث المخزون)"
# التأكيد بيغيّر المخزون والحسابات: يظهر ويشتغل بس للي عنده صلاحية التعديل (مش العرض بس)
_confirm.allowed_permissions = ("change",)


class ConfirmedFilter(admin.SimpleListFilter):
    """فلتر الحالة بكلام واضح بدل نعم/لا"""
    title = "الحالة"
    parameter_name = "status"
    labels = ("مستنية تأكيد", "اتأكدت")

    def lookups(self, request, model_admin):
        return [("pending", self.labels[0]), ("done", self.labels[1])]

    def queryset(self, request, queryset):
        if self.value() == "pending":
            return queryset.filter(is_confirmed=False)
        if self.value() == "done":
            return queryset.filter(is_confirmed=True)
        return queryset


class PurchaseStatusFilter(ConfirmedFilter):
    labels = ("مستنية تأكيد الاستلام", "اتأكد استلامها")


class PurchaseInvoiceForm(forms.ModelForm):
    """فاتورة التوريد + طرق السداد للمورد (كاش + محفظة + إنستاباي ...)، فاضي = على الحساب"""
    pay_split = forms.CharField(label="طرق الدفع", required=False, widget=forms.HiddenInput)

    class Meta:
        model = PurchaseInvoice
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.payment_plan:
            from .treasury import split_initial
            self.initial.setdefault("pay_split", split_initial(self.instance.payment_plan))

    def clean_pay_split(self):
        from .treasury import split_plan
        try:
            return split_plan(self.cleaned_data.get("pay_split"), "اختار الخزنة لكل طريقة سداد")
        except ValidationError as e:
            raise forms.ValidationError(e.messages[0])


@admin.register(PurchaseInvoice)
class PurchaseInvoiceAdmin(admin.ModelAdmin):
    form = PurchaseInvoiceForm
    list_display = ("id", "supplier", "date", "total", "is_confirmed", "receipt_display", "paid_display")

    @admin.display(description="السداد")
    def paid_display(self, obj):
        paid = sum((Decimal(str(p.get("amount") or 0)) for p in obj.payment_plan or []), Decimal("0"))
        if not paid:
            return "على الحساب"
        return f"{paid:,.2f} (" + " + ".join(p.get("name", "") for p in obj.payment_plan) + ")"

    def save_model(self, request, obj, form, change):
        if not obj.is_confirmed:
            obj.payment_plan = form.cleaned_data.get("pay_split") or []
        super().save_model(request, obj, form, change)
    list_filter = (PurchaseStatusFilter, "supplier")

    @admin.display(description="استلام المخزن")
    def receipt_display(self, obj):
        from django.utils.html import format_html
        if obj.receipt_status == "diff":
            return format_html('<span style="color:#fe0000;font-weight:700">⚠ فيه فرق</span>')
        if obj.receipt_status == "ok":
            return "✓ مطابق"
        return "—"
    search_fields = ("supplier__name", "=id")
    date_hierarchy = "date"
    inlines = [PurchaseItemInline]
    actions = [_confirm, _purchase_labels]
    change_form_template = "admin/trade/purchaseinvoice/change_form.html"

    def render_change_form(self, request, context, *args, **kwargs):
        from .sale_admin import item_rows_data
        from .treasury import cheque_box_ids
        context["item_data"] = {"models": item_rows_data(cost=True), "cheque_boxes": cheque_box_ids(), "box_names": {
            b.pk: b.name for b in CashBox.objects.filter(is_active=True).exclude(method="shipping")}}
        return super().render_change_form(request, context, *args, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        from .sale_admin import _no_icons
        return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))


from .sale_admin import make_admin  # noqa: E402

admin.site.register(SaleInvoice, make_admin(_confirm))


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("name", "shop_name", "phone", "governorate", "area", "customer_type", "credit_limit", "seller")
    list_filter = ("customer_type", "governorate")
    search_fields = ("name", "shop_name", "phone", "other_phones")

    def get_readonly_fields(self, request, obj=None):
        ro = []
        # البائع المرتبط بالعميل: مدير الحسابات بس يقدر يغيّره
        if not request.user.has_perm("trade.change_customer_seller"):
            ro.append("seller")
        if not request.user.has_perm("trade.import_data"):
            ro += ["opening_balance", "opening_date"]
        return ro


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("customer", "amount", "date", "method", "invoice")
    list_filter = ("method",)
    search_fields = ("customer__name", "customer__phone")


class OnlineOrderItemInline(admin.TabularInline):
    model = OnlineOrderItem
    extra = 0
    can_delete = False
    readonly_fields = ("variant", "quantity", "unit_price", "unit_cost")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(OnlineOrder)
class OnlineOrderAdmin(admin.ModelAdmin):
    """للاطلاع والبحث فقط. الإنشاء وتغيير الحالة من صفحة الأونلاين لحماية المخزون"""
    list_display = ("id", "customer_name", "phone", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("customer_name", "phone")
    inlines = [OnlineOrderItemInline]
    readonly_fields = ("status", "discount", "shipping_fee", "shipping_cost",
                       "created_at", "updated_at")

    def has_add_permission(self, request):
        return False


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "supplier_type", "categories_display", "opening_balance")
    list_filter = ("supplier_type",)
    search_fields = ("name", "phone", "other_phones")

    def get_readonly_fields(self, request, obj=None):
        if request.user.has_perm("trade.import_data"):
            return []
        return ["opening_balance", "opening_date"]
@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("title", "name", "box", "amount", "date", "from_custody")
    list_filter = ("date", "box")
    search_fields = ("title", "name", "description")
    fields = ("title", "amount", "date", "name", "box", "description")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "box":
            kwargs["queryset"] = CashBox.objects.filter(is_active=True).exclude(method__in=["shipping", "cheque"])
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(boolean=True, description="من عهدة شخص")
    def from_custody(self, obj):
        return obj.custody_clearance_id is not None

    # المصروف اللي اتسجل من تصفية عهدة بيتعدل من هناك بس (عشان رصيد العهدة يفضل مظبوط)
    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.custody_clearance_id:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.custody_clearance_id:
            return False
        return super().has_delete_permission(request, obj)


@admin.register(CustodySettlement)
class CustodySettlementAdmin(admin.ModelAdmin):
    """للاطلاع فقط. التسجيل من صفحة العهدة (فيها فحص الصورة والمبالغ)"""
    list_display = ("id", "amount", "received_by", "method", "settled_at", "proof")
    search_fields = ("received_by", "notes")
    list_filter = ("method",)
    exclude = ("screenshot",)
    readonly_fields = ("amount", "holder", "received_by", "method", "settled_at", "notes",
                       "created_by", "created_at")

    @admin.display(boolean=True, description="إثبات")
    def proof(self, obj):
        return obj.has_proof

    def has_add_permission(self, request):
        return False


@admin.register(CustodyDeposit)
class CustodyDepositAdmin(admin.ModelAdmin):
    list_display = ("id", "amount", "date", "note", "created_by")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """سجل المراجعة للاطلاع فقط: مفيش إضافة ولا تعديل ولا حذف من هنا"""
    list_display = ("created_at", "username", "action", "model", "object_repr", "ip")
    list_filter = ("action", "model")
    search_fields = ("username", "object_repr", "model")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ================= الخزينة والبائعين =================
@admin.register(Seller)
class SellerAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "is_commissionable", "is_active")
    autocomplete_fields = ("user",)


@admin.register(CommissionRate)
class CommissionRateAdmin(admin.ModelAdmin):
    list_display = ("channel", "rate")


@admin.register(CashBox)
class CashBoxAdmin(admin.ModelAdmin):
    list_display = ("name", "method", "holder", "balance_display", "is_active")
    readonly_fields = ("balance_display",)

    @admin.display(description="الرصيد")
    def balance_display(self, obj):
        return obj.balance


@admin.register(CashEntry)
class CashEntryAdmin(admin.ModelAdmin):
    """حركات الخزن للاطلاع. الإضافة هنا للرصيد الافتتاحي / التسوية بس (كل الباقي بيتسجل من الشاشات)"""
    list_display = ("date", "box", "kind", "amount", "description")
    list_filter = ("box", "kind")
    search_fields = ("description",)
    fields = ("box", "amount", "date", "description")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return []
        return [f.name for f in self.model._meta.fields]

    def get_fields(self, request, obj=None):
        return self.fields if obj is None else [f.name for f in self.model._meta.fields]

    def save_model(self, request, obj, form, change):
        if not change:
            obj.kind = "adjust"
            obj.description = obj.description or "رصيد افتتاحي / تسوية"
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Cheque)
class ChequeAdmin(admin.ModelAdmin):
    """للاطلاع والتصحيح (رقم/بنك/تاريخ). التسجيل من الدفع بخزنة شيكات، والصرف/الرفض من "تقرير الشيكات"."""
    list_display = ("number", "bank", "direction", "party_name", "amount", "due_date", "status")
    list_filter = ("direction", "status", "due_date")
    search_fields = ("number", "bank", "customer__name", "supplier__name")
    readonly_fields = ("direction", "amount", "box", "entry", "customer", "supplier", "status", "settled_box",
                       "settled_at", "settled_by")

    @admin.display(description="العميل/المورد")
    def party_name(self, obj):
        return obj.party or "—"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CashTransfer)
class CashTransferAdmin(admin.ModelAdmin):
    list_display = ("date", "from_box", "to_box", "amount", "note", "created_by")
    fields = ("from_box", "to_box", "amount", "date", "note")

    def save_model(self, request, obj, form, change):
        if change:
            return  # التحويل المسجل ما بيتعدلش
        create_transfer(obj.from_box, obj.to_box, obj.amount, obj.date, obj.note, request.user)

    def has_change_permission(self, request, obj=None):
        return False if obj is not None else super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SupplierPayment)
class SupplierPaymentAdmin(admin.ModelAdmin):
    list_display = ("date", "supplier", "kind", "amount", "box", "notes")
    list_filter = ("kind", "supplier")

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ================= المرتجعات (من لوحة الإدارة) =================
from . import return_admin as _ret  # noqa: E402


class PurchaseReturnItemInline(_ret.PurchaseReturnItemInline, admin.TabularInline):
    model = PurchaseReturnItem


class SaleReturnItemInline(_ret.SaleReturnItemInline, admin.TabularInline):
    model = SaleReturnItem


def _confirm_returns(modeladmin, request, queryset):
    for ret in queryset:
        try:
            ret.confirm()
            messages.success(request, f"تم تأكيد {ret}")
        except ValidationError as e:
            messages.error(request, f"{ret}: {' '.join(e.messages)}")


_confirm_returns.short_description = "تأكيد المرتجعات المحددة (تحديث المخزون والحسابات)"
_confirm_returns.allowed_permissions = ("change",)


@admin.register(PurchaseReturn)
class PurchaseReturnAdmin(admin.ModelAdmin):
    list_display = ("id", "supplier", "date", "total", "is_confirmed")
    list_filter = (ConfirmedFilter, "supplier")
    search_fields = ("supplier__name", "=id")
    date_hierarchy = "date"
    inlines = [PurchaseReturnItemInline]
    actions = []              # التأكيد بيتعمل من المخزن ("استلام المرتجعات")
    readonly_fields = ("is_confirmed",)
    change_form_template = "admin/trade/purchasereturn/change_form.html"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        return _ret._no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))

    def render_change_form(self, request, context, *args, **kwargs):
        from .sale_admin import item_rows_data
        from .treasury import cheque_box_ids
        context["item_data"] = {"models": item_rows_data(cost=True), "cheque_boxes": cheque_box_ids(), "box_names": {
            b.pk: b.name for b in CashBox.objects.filter(is_active=True).exclude(method="shipping")}}
        if context.get("original") and context["original"].pk:
            from django.urls import reverse
            context["print_url"] = reverse("purchase_return_print", args=[context["original"].pk])
        return super().render_change_form(request, context, *args, **kwargs)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_confirmed:
            return False
        return super().has_change_permission(request, obj)


def invoice_discount_note(inv):
    """تنبيه لو فاتورة البيع عليها خصم: المرتجع بيترد بسعر القطعة بعد نصيبها من الخصم"""
    if not inv.discount:
        return ""
    gross = sum((i.quantity * i.unit_price for i in inv.items.all()), Decimal("0"))
    pct = f" ({inv.discount * 100 / gross:.1f}%)" if gross else ""
    return (f"⚠️ فاتورة البيع #{inv.pk} عليها خصم {inv.discount:,.2f}{pct}. قيمة المرتجع بتتحسب بسعر القطعة "
            f"بعد نصيبها من الخصم (مش بسعرها الكامل)، فالخصم بيرجع من قيمة المرتجع.")


@admin.register(SaleReturn)
class SaleReturnAdmin(admin.ModelAdmin):
    list_display = ("id", "invoice", "date", "refund_mode", "refund_box", "total", "is_confirmed")
    list_filter = ("refund_mode", "is_confirmed")
    inlines = [SaleReturnItemInline]
    actions = []              # التأكيد بيتعمل من المخزن ("استلام المرتجعات")
    readonly_fields = ("is_confirmed", "discount_note")
    change_form_template = "admin/trade/salereturn/change_form.html"
    form = _ret.SaleReturnForm

    def get_fields(self, request, obj=None):
        fields = [f for f in super().get_fields(request, obj) if f != "customer"]
        fields.insert(fields.index("invoice") if "invoice" in fields else 0, "customer")
        return fields

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        return _ret._no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))

    @admin.display(description="خصم فاتورة البيع")
    def discount_note(self, obj):
        if obj is None or not obj.invoice_id:
            return "بيظهر لما تختار الفاتورة"
        return invoice_discount_note(obj.invoice) or "الفاتورة من غير خصم"

    def render_change_form(self, request, context, *args, **kwargs):
        # بيانات خصم كل فاتورة عشان التنبيه يظهر أول ما تختارها
        notes = {}
        for inv in SaleInvoice.objects.filter(is_confirmed=True, discount__gt=0).prefetch_related("items"):
            notes[inv.pk] = invoice_discount_note(inv)
        context["discount_notes"] = notes
        context["item_data"] = _ret.sale_return_data()
        context["item_data"]["box_names"] = {b.pk: b.name for b in CashBox.objects.filter(is_active=True)
                                             .exclude(method="shipping")}
        from .treasury import cheque_box_ids
        context["item_data"]["cheque_boxes"] = cheque_box_ids()
        if context.get("original") and context["original"].pk:
            from django.urls import reverse
            o = context["original"]
            context["print_url"] = reverse("return_print", args=[o.group or str(o.pk)])
        return super().render_change_form(request, context, *args, **kwargs)

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id:
            obj.created_by = request.user
        if not obj.is_confirmed:
            obj.refund_plan = form.cleaned_data.get("refund_split") or []     # بتتسجل في الخزن وقت التأكيد
        super().save_model(request, obj, form, change)
        note = invoice_discount_note(obj.invoice) if obj.invoice_id else ""
        if note:
            messages.warning(request, note)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_confirmed:
            return False
        return super().has_change_permission(request, obj)


# ================= متابعة التحصيل =================
from .models import (BOMLine, DebtFollowUp, MaterialPurchase, MaterialPurchaseItem,  # noqa: E402
                     ProductionMaterial, ProductionOrder, ProductionOutput, RawMaterial)


@admin.register(DebtFollowUp)
class DebtFollowUpAdmin(admin.ModelAdmin):
    list_display = ("customer", "note", "next_date", "created_by", "created_at")
    list_filter = ("next_date",)
    search_fields = ("customer__name", "note")
    autocomplete_fields = ("customer",)

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


# ================= الإنتاج =================
@admin.register(RawMaterial)
class RawMaterialAdmin(admin.ModelAdmin):
    list_display = ("name", "unit", "quantity", "avg_cost", "low_stock_level", "is_active")
    list_filter = ("unit", "is_active")
    search_fields = ("name",)
    readonly_fields = ("quantity", "avg_cost")


class BOMLineInline(admin.TabularInline):
    model = BOMLine
    extra = 1
    autocomplete_fields = ("material",)


# مكونات القطعة بتتعدل من صفحة الموديل نفسها
ClothingModelAdmin.inlines = [VariantInline, BOMLineInline]


class MaterialPurchaseItemInline(admin.TabularInline):
    model = MaterialPurchaseItem
    extra = 3
    autocomplete_fields = ("material",)


def _confirm_material_purchases(modeladmin, request, queryset):
    for p in queryset:
        try:
            p.confirm()
            messages.success(request, f"تم تأكيد {p} وإضافة الخامات للمخزن")
        except ValidationError as e:
            messages.error(request, f"{p}: {' '.join(e.messages)}")


_confirm_material_purchases.short_description = "تأكيد الاستلام (إضافة الخامات للمخزن)"
_confirm_material_purchases.allowed_permissions = ("change",)


@admin.register(MaterialPurchase)
class MaterialPurchaseAdmin(admin.ModelAdmin):
    list_display = ("id", "supplier", "date", "total", "is_confirmed")
    list_filter = ("is_confirmed",)
    inlines = [MaterialPurchaseItemInline]
    actions = [_confirm_material_purchases]

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_confirmed:
            return False
        return super().has_change_permission(request, obj)


class ProductionOutputInline(admin.TabularInline):
    model = ProductionOutput
    extra = 3

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # المقاسات بتاعة موديل الأمر بس
        if db_field.name == "variant":
            obj_id = request.resolver_match.kwargs.get("object_id")
            if obj_id:
                order = ProductionOrder.objects.filter(pk=obj_id).first()
                if order:
                    kwargs["queryset"] = Variant.objects.filter(model=order.model_id)
            kwargs.setdefault("queryset", Variant.objects.select_related("model"))
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ProductionMaterialInline(admin.TabularInline):
    model = ProductionMaterial
    extra = 1
    readonly_fields = ("unit_cost",)
    autocomplete_fields = ("material",)


def _po_action(method, done_msg):
    def action(modeladmin, request, queryset):
        for o in queryset:
            try:
                getattr(o, method)()
                messages.success(request, f"{o}: {done_msg}")
            except ValidationError as e:
                messages.error(request, f"{o}: {' '.join(e.messages)}")
    action.__name__ = f"po_{method}"
    return action


_po_bom = _po_action("fill_from_bom", "اتحسبت الخامات من مكونات الموديل")
_po_bom.short_description = "احسب الخامات من مكونات الموديل (BOM)"
_po_bom.allowed_permissions = ("change",)
_po_complete = _po_action("complete", "اتسلّم للمخزن واتحسبت تكلفة القطعة")
_po_complete.short_description = "تسليم للمخزن (صرف الخامات وإضافة القطع)"
_po_complete.allowed_permissions = ("change",)
_po_cancel = _po_action("cancel", "اتلغى")
_po_cancel.short_description = "إلغاء الأوامر المحددة"
_po_cancel.allowed_permissions = ("change",)


@admin.register(ProductionOrder)
class ProductionOrderAdmin(admin.ModelAdmin):
    list_display = ("id", "model", "date", "workshop", "pieces_display", "status",
                    "unit_cost_display")
    list_filter = ("status", "model")
    search_fields = ("model__name", "model__code", "workshop")
    inlines = [ProductionOutputInline, ProductionMaterialInline]
    actions = [_po_bom, _po_complete, _po_cancel]
    readonly_fields = ("status", "material_cost", "unit_cost", "completed_at", "estimate_display")

    @admin.display(description="القطع")
    def pieces_display(self, obj):
        return obj.pieces

    @admin.display(description="تكلفة القطعة")
    def unit_cost_display(self, obj):
        if obj.status == obj.DONE:
            return f"{obj.unit_cost:,.2f}"
        est = obj.estimate()
        return f"~{est['unit_cost']:,.2f} (متوقع)" if est["pieces"] else "—"

    @admin.display(description="التكلفة المتوقعة")
    def estimate_display(self, obj):
        if not obj.pk:
            return "احفظ الأمر الأول"
        e = obj.estimate()
        return (f"{e['pieces']} قطعة — خامات {e['material_cost']:,.2f} + مصنعية "
                f"{obj.labor_cost_per_piece * e['pieces']:,.2f} + مصاريف {obj.other_costs:,.2f} "
                f"= {e['total']:,.2f} ← القطعة {e['unit_cost']:,.2f}")

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.status != obj.DRAFT:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.status == obj.DONE:
            return False
        return super().has_delete_permission(request, obj)


# ================= عهد الأشخاص =================
from .models import CustodyClearance, CustodyHolder  # noqa: E402


@admin.register(CustodyHolder)
class CustodyHolderAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "phone", "is_active", "balance_display")
    search_fields = ("name", "phone", "user__username")
    list_filter = ("is_active",)

    @admin.display(description="رصيد العهدة")
    def balance_display(self, obj):
        return f"{obj.totals()['balance']:,.2f}"


@admin.register(CustodyClearance)
class CustodyClearanceAdmin(admin.ModelAdmin):
    """للاطلاع. الطلب والموافقة من صفحة عهدة الشخص (فيها فحص الرصيد والصلاحية)"""
    list_display = ("holder", "kind", "amount", "date", "status", "requested_by", "reviewed_by")
    list_filter = ("status", "kind", "holder")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ================= الحضور =================
from .models import Attendance, Workplace  # noqa: E402


@admin.register(Workplace)
class WorkplaceAdmin(admin.ModelAdmin):
    list_display = ("name", "latitude", "longitude", "radius_m", "is_active", "employees")
    change_form_template = "admin/trade/workplace/change_form.html"

    @admin.display(description="الموظفين اللي بيبصموا هنا")
    def employees(self, obj):
        return "، ".join(str(p) for p in obj.employeeprofile_set.select_related("user")) or "—"


@admin.register(Attendance)
class AttendanceAdmin(admin.ModelAdmin):
    """للاطلاع بس: البصمة بتتسجل من الموبايل بصورة لايف، ومحدش يقدر يعدّلها"""
    list_display = ("user", "kind", "at", "inside", "distance_m", "workplace")
    list_filter = ("kind", "inside", "user")
    date_hierarchy = "at"
    exclude = ("photo",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


# ================= المستخدمين والأدوار: الصلاحيات بأسماء عربي مفهومة =================
from django import forms  # noqa: E402
from django.contrib.auth.admin import GroupAdmin, UserAdmin  # noqa: E402
from django.contrib.auth.models import Group, Permission, User  # noqa: E402

PERM_ACTIONS = {"add": "إضافة", "change": "تعديل", "delete": "حذف", "view": "عرض"}
# صلاحيات فنية مالهاش لازمة للمستخدم العادي
HIDDEN_PERM_APPS = ("admin", "contenttypes", "sessions")


def permission_label(perm):
    """'عميل — إضافة' بدل 'trade | عميل | Can add عميل'"""
    model = perm.content_type.model_class()
    name = str(model._meta.verbose_name) if model else perm.content_type.model
    action, _, rest = perm.codename.partition("_")
    if action in PERM_ACTIONS and model and rest == model._meta.model_name:
        return f"{name} — {PERM_ACTIONS[action]}"
    return f"{name} — {perm.name}"   # صلاحيات خاصة (اسمها عربي أصلاً)


class PermissionField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return permission_label(obj)


def _permissions_field(db_field, request, admin_obj, **kwargs):
    kwargs["queryset"] = (Permission.objects.exclude(content_type__app_label__in=HIDDEN_PERM_APPS)
                          .exclude(content_type__app_label="auth", content_type__model="permission")
                          .select_related("content_type")
                          .order_by("content_type__app_label", "content_type__model", "codename"))
    kwargs["form_class"] = PermissionField
    kwargs.setdefault("widget", admin.widgets.FilteredSelectMultiple(db_field.verbose_name, False))
    kwargs["required"] = False
    return db_field.formfield(**kwargs)


admin.site.unregister(User)
admin.site.unregister(Group)


@admin.register(User)
class SpiritUserAdmin(UserAdmin):
    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "user_permissions":
            return _permissions_field(db_field, request, self, **kwargs)
        return super().formfield_for_manytomany(db_field, request, **kwargs)


@admin.register(Group)
class SpiritGroupAdmin(GroupAdmin):
    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "permissions":
            return _permissions_field(db_field, request, self, **kwargs)
        return super().formfield_for_manytomany(db_field, request, **kwargs)


# ================= الموظفين والمأموريات والجرد =================
from .models import (EmployeeProfile, EmployeeTxn, LeaveRequest, Mission, MissionPoint,  # noqa: E402
                     StockCount, StockCountLine)


@admin.register(EmployeeProfile)
class EmployeeProfileAdmin(admin.ModelAdmin):
    list_display = ("__str__", "job_title", "workplace", "manager", "monthly_salary", "shift_start", "shift_end",
                    "is_active")
    list_editable = ("workplace",)
    list_filter = ("is_active", "workplace")
    autocomplete_fields = ("user", "manager")
    search_fields = ("user__username", "user__first_name", "user__last_name", "job_title")


class _ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(EmployeeTxn)
class EmployeeTxnAdmin(_ReadOnly):
    list_display = ("user", "date", "kind", "amount", "description")
    list_filter = ("kind", "user")


@admin.register(LeaveRequest)
class LeaveRequestAdmin(_ReadOnly):
    list_display = ("user", "kind", "start_date", "end_date", "hours", "status", "reviewed_by")
    list_filter = ("status", "kind")


class MissionPointInline(admin.TabularInline):
    model = MissionPoint
    extra = 0
    exclude = ("photo",)
    readonly_fields = ("kind", "at", "latitude", "longitude", "accuracy_m", "note")
    can_delete = False


@admin.register(Mission)
class MissionAdmin(_ReadOnly):
    list_display = ("user", "purpose", "started_at", "ended_at", "status")
    list_filter = ("status", "user")
    inlines = [MissionPointInline]


@admin.register(StockCount)
class StockCountAdmin(_ReadOnly):
    list_display = ("name", "status", "created_by", "created_at", "applied_at")



# ================= الموقع =================
from .models import HeroSlide, ProductImage, ShippingZone, StoreSettings, WebOrder, WebOrderItem  # noqa: E402


@admin.register(HeroSlide)
class HeroSlideAdmin(admin.ModelAdmin):
    list_display = ("title", "subtitle", "sort", "is_active")
    list_editable = ("sort", "is_active")


@admin.register(ShippingZone)
class ShippingZoneAdmin(admin.ModelAdmin):
    list_display = ("name", "fee", "days", "is_active", "sort")
    list_editable = ("fee", "days", "is_active", "sort")
    search_fields = ("name",)


@admin.register(StoreSettings)
class StoreSettingsAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return not StoreSettings.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.shortcuts import redirect
        obj = StoreSettings.get()
        return redirect("admin:trade_storesettings_change", obj.pk)


class WebOrderItemInline(admin.TabularInline):
    model = WebOrderItem
    extra = 0
    can_delete = False
    readonly_fields = ("variant", "quantity", "unit_price")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(WebOrder)
class WebOrderAdmin(admin.ModelAdmin):
    list_display = ("id", "customer_name", "phone", "zone_name", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("customer_name", "phone")
    inlines = [WebOrderItemInline]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ProductImage)
class ProductImageAdmin(admin.ModelAdmin):
    list_display = ("model", "color", "sort")
    list_filter = ("model",)



# ================= المخازن وأذونات الصرف =================
from .models import StockLevel, StockTransfer, StockTransferItem, Warehouse  # noqa: E402


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "pieces", "is_active")
    list_filter = ("kind", "is_active")

    @admin.display(description="عدد القطع")
    def pieces(self, obj):
        from .models import level_map
        if obj.kind == Warehouse.FABRIC:
            return "—"
        return sum(q for q in level_map(obj).values() if q > 0)


class StockTransferItemInline(_ret.TransferItemInline, admin.TabularInline):
    model = StockTransferItem


@admin.register(StockTransfer)
class StockTransferAdmin(admin.ModelAdmin):
    list_display = ("id", "date", "from_warehouse", "to_warehouse", "status", "received", "sale_invoice")
    list_filter = ("status", "received", "from_warehouse", "to_warehouse")
    inlines = [StockTransferItemInline]
    readonly_fields = ("status", "received", "received_by", "received_at", "sale_invoice")
    change_form_template = "admin/trade/stocktransfer/change_form.html"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        f = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("from_warehouse", "to_warehouse") and f is not None:
            f.queryset = Warehouse.objects.filter(is_active=True).exclude(kind=Warehouse.FABRIC)
            if db_field.name == "from_warehouse":
                f.initial = getattr(Warehouse.main(), "pk", None)
            else:
                f.initial = getattr(Warehouse.shop(), "pk", None)
        return _ret._no_icons(f)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.status == StockTransfer.SENT:
            return False
        return super().has_change_permission(request, obj)

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def render_change_form(self, request, context, *args, **kwargs):
        context["item_data"] = {"warehouses": _ret.warehouse_items_data()}
        o = context.get("original")
        if o and o.pk:
            from django.urls import reverse
            context["print_url"] = reverse("dispatch_print") + f"?ids={o.pk}"
        return super().render_change_form(request, context, *args, **kwargs)


@admin.register(StockLevel)
class StockLevelAdmin(_ReadOnly):
    list_display = ("warehouse", "variant", "quantity")
    list_filter = ("warehouse",)
    search_fields = ("variant__model__code", "variant__model__name", "variant__barcode")


# ================= بيان القص =================
from .models import CutReceipt, CutSheet  # noqa: E402


class CutSheetForm(forms.ModelForm):
    class Meta:
        model = CutSheet
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # اللون اختيار من ألوان الأصناف المتكوّدة (بيتأكد في clean إنه لون الصنف ده)
        colors = sorted(set(Variant.objects.exclude(color="").values_list("color", flat=True)))
        self.fields["color"].widget = forms.TextInput(attrs={"list": "cut-colors", "autocomplete": "off"})
        self.fields["color"].help_text = (self.fields["color"].help_text
                                          + f'<datalist id="cut-colors">{"".join(f"<option value={c!r}>" for c in colors)}</datalist>')


class CutReceiptInline(admin.TabularInline):
    model = CutReceipt
    extra = 0
    can_delete = False
    fields = ("date", "series", "pieces", "sizes", "unit_cost", "warehouse", "created_by")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(CutSheet)
class CutSheetAdmin(admin.ModelAdmin):
    form = CutSheetForm
    list_display = ("model", "fabric", "color", "date", "pieces", "remaining_display", "cost_display")
    list_filter = ("model",)
    search_fields = ("model__code", "model__name", "fabric", "color")
    autocomplete_fields = ("model",)
    inlines = [CutReceiptInline]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        from .sale_admin import _no_icons
        return _no_icons(super().formfield_for_dbfield(db_field, request, **kwargs))
    fieldsets = (
        ("البيان الرئيسي", {"fields": ("model", "color", "fabric", "date", "unit", "price", "received_qty", "pieces")}),
        ("العملي (المتوقع)", {"fields": ("spread_weight", "pieces_per_spread", "waste_pct")}),
        ("الفعلي", {"fields": ("actual_used",)}),
        ("المصاريف على القطعة", {"fields": ("labor", "accessories", "lining", "salia", "washing", "expenses",
                                             "transport", "notes")}),
    )

    @admin.display(description="المتبقي عند المصنع")
    def remaining_display(self, obj):
        return obj.remaining

    @admin.display(description="تكلفة القطعة")
    def cost_display(self, obj):
        return f"{obj.unit_cost:,.2f}"

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.receipts.exists():
            return False                      # اتستلم منه: مايتمسحش
        return super().has_delete_permission(request, obj)

    def _back(self, request, response):
        if "_continue" in request.POST or "_addanother" in request.POST:
            return response
        from django.shortcuts import redirect
        return redirect("cut_sheets")

    def response_add(self, request, obj, post_url_continue=None):
        return self._back(request, super().response_add(request, obj, post_url_continue))

    def response_change(self, request, obj):
        return self._back(request, super().response_change(request, obj))
