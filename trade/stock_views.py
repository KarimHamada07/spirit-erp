from decimal import Decimal

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import ClothingModel, PurchaseInvoice

DEC = DecimalField(max_digits=14, decimal_places=2)

SIZE_ORDER = {
    "XXS": 0, "XS": 1, "S": 2, "M": 3, "L": 4, "XL": 5,
    "XXL": 6, "2XL": 6, "XXXL": 7, "3XL": 7, "4XL": 8,
    "FREE": 9, "FREE SIZE": 9,
}


def _size_key(variant):
    """ترتيب منطقي للمقاسات: S, M, L, XL ثم الأرقام ثم أي نص آخر"""
    s = variant.size.strip().upper()
    if s in SIZE_ORDER:
        return (0, SIZE_ORDER[s], "", variant.color)
    try:
        return (1, float(s), "", variant.color)
    except ValueError:
        return (2, 0, s, variant.color)


def _show_values(user):
    """قيم المخزون والتكلفة والأسعار لمدير الحسابات بس"""
    return user.is_superuser or user.has_perm("trade.approve_saleinvoice")


@staff_member_required
def inventory(request):
    if not request.user.has_perm("trade.view_variant"):
        raise PermissionDenied
    models_qs = (ClothingModel.objects
                 .annotate(
                     total_qty=Coalesce(Sum("variants__quantity"), 0),
                     variants_count=Count("variants", distinct=True),
                     low_variants=Count(
                         "variants",
                         filter=Q(variants__quantity__lte=F("low_stock_level")),
                         distinct=True),
                     stock_value=Coalesce(
                         Sum(F("variants__quantity") * F("variants__avg_cost"),
                             output_field=DEC),
                         Decimal("0"), output_field=DEC),
                 )
                 .order_by("name"))
    cat = request.GET.get("cat", "")
    all_items = list(models_qs)
    from .holds import held_by_model
    from .models import ProductImage
    held = held_by_model()
    thumbs = {}
    for img in ProductImage.objects.order_by("sort", "id"):
        thumbs.setdefault(img.model_id, img.thumb_url)
    for m in all_items:
        m.held = held.get(m.pk, 0)
        m.thumb = thumbs.get(m.pk, "")
    counts = {}
    for m in all_items:
        counts[m.category] = counts.get(m.category, 0) + m.total_qty
    categories = [{"key": k, "label": label, "qty": counts.get(k, 0)}
                  for k, label in ClothingModel.CATEGORIES if k in counts]
    if "" in counts and categories:
        categories.append({"key": "none", "label": "من غير تصنيف", "qty": counts[""]})
    items = all_items
    if cat:
        items = [m for m in all_items if m.category == ("" if cat == "none" else cat)]

    context = {
        **admin.site.each_context(request),
        "title": "المخزون",
        "items": items,
        "categories": categories,
        "cat": cat,
        "grand_qty": sum(m.total_qty for m in items),
        "grand_held": sum(m.held for m in items),
        "grand_value": sum((m.stock_value for m in items), Decimal("0")),
        "models_count": len(items),
        "low_total": sum(m.low_variants for m in items),
        "show_values": _show_values(request.user),
    }
    return render(request, "trade/inventory.html", context)


@staff_member_required
def inventory_detail(request, pk):
    if not request.user.has_perm("trade.view_variant"):
        raise PermissionDenied
    model = get_object_or_404(ClothingModel, pk=pk)
    variants = sorted(model.variants.all(), key=_size_key)
    from .holds import held_by_variant
    from .models import Warehouse, level_map, shop_reserved
    held = held_by_variant(v.pk for v in variants)
    ids = [v.pk for v in variants]
    whs = list(Warehouse.objects.filter(is_active=True).exclude(kind=Warehouse.FABRIC))
    wh_levels = {w.pk: level_map(w, ids) for w in whs}
    reserved = shop_reserved(ids)

    rows = []
    for v in variants:
        if v.quantity <= 0:
            status = "out"
        elif v.quantity <= model.low_stock_level:
            status = "low"
        else:
            status = "ok"
        rows.append({
            "variant": v,
            "value": v.quantity * v.avg_cost,
            "status": status,
            "held": held.get(v.pk),
            "by_wh": [wh_levels[w.pk].get(v.pk, 0) for w in whs],
            "reserved": reserved.get(v.pk, 0),
        })

    total_qty = sum(r["variant"].quantity for r in rows)
    max_qty = max([r["variant"].quantity for r in rows], default=0) or 1
    for r in rows:
        r["percent"] = int(r["variant"].quantity * 100 / max_qty)

    context = {
        **admin.site.each_context(request),
        "title": f"{model.code} — {model.name}",
        "model": model,
        "rows": rows,
        "total_qty": total_qty,
        "total_held": sum(h["total"] for h in held.values()),
        "warehouses": whs,
        "show_values": _show_values(request.user),
        "total_value": sum((r["value"] for r in rows), Decimal("0")),
        "low_limit": model.low_stock_level,
    }
    return render(request, "trade/inventory_detail.html", context)


@staff_member_required
@require_POST
def purchase_confirm(request, pk):
    """تأكيد استلام فاتورة توريد من لوحة التحكم (يحدّث المخزون)"""
    if not request.user.has_perm("trade.change_purchaseinvoice"):
        raise PermissionDenied
    try:
        with transaction.atomic():
            invoice = PurchaseInvoice.objects.select_for_update().get(pk=pk)
            invoice.confirm()
        messages.success(
            request, f"تم تأكيد فاتورة التوريد #{pk} وتحديث المخزون")
    except PurchaseInvoice.DoesNotExist:
        messages.error(request, "الفاتورة غير موجودة")
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    except ZeroDivisionError:
        messages.error(request, "الفاتورة فيها بند كميته صفر، عدّله ثم أكّد")
    return redirect("dashboard")
