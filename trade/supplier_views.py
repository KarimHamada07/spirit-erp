"""الموردين: الأرصدة وكشف الحساب"""
from decimal import Decimal

from django.contrib import admin
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, render

from .customer_views import _period, statement_response
from .models import Supplier
from .statements import supplier_statement


@staff_member_required
def suppliers(request):
    if not request.user.has_perm("trade.view_supplier"):
        raise PermissionDenied
    q = request.GET.get("q", "").strip()
    rows = []
    for s in Supplier.objects.order_by("name"):
        if q and q.lower() not in s.name.lower() and q not in (s.phone or "") \
                and q not in (s.other_phones or "") and q.lstrip("#") != str(s.pk):
            continue
        rows.append({"supplier": s, "balance": s.balance})
    rows.sort(key=lambda r: (-r["balance"], r["supplier"].name))
    return render(request, "trade/suppliers.html", {
        **admin.site.each_context(request), "title": "الموردين", "rows": rows, "q": q,
        "payable": sum((r["balance"] for r in rows if r["balance"] > 0), Decimal("0")),
        "advances": -sum((r["balance"] for r in rows if r["balance"] < 0), Decimal("0")),
        "can_pay": request.user.has_perm("trade.add_supplierpayment"),
    })


@staff_member_required
def supplier_statement_view(request, pk, fmt="pdf"):
    if not request.user.has_perm("trade.view_supplier"):
        raise PermissionDenied
    supplier = get_object_or_404(Supplier, pk=pk)
    d1, d2 = _period(request)
    return statement_response(supplier_statement(supplier, d1, d2), fmt, f"supplier-{supplier.pk}")


@staff_member_required
def supplier_statement_page(request):
    """كشف حساب مورد على الشاشة: تختار المورد والفترة، ومنها PDF أو Excel"""
    from urllib.parse import urlencode
    from django.urls import reverse
    if not request.user.has_perm("trade.view_supplier"):
        raise PermissionDenied
    suppliers_qs = Supplier.objects.order_by("name")
    supplier = suppliers_qs.filter(pk=request.GET.get("supplier") or 0).first()
    d1, d2 = _period(request)
    st, links, table, tt = None, {}, [], {}
    if supplier:
        from .statements import statement_table
        st = supplier_statement(supplier, d1, d2)
        table, tt = statement_table(st)
        q = urlencode({k: v for k, v in (("from", d1 or ""), ("to", d2 or "")) if v})
        for fmt in ("pdf", "xlsx"):
            links[fmt] = reverse("supplier_statement", args=[supplier.pk, fmt]) + (f"?{q}" if q else "")
    return render(request, "trade/supplier_statement.html", {
        **admin.site.each_context(request), "title": "كشف حساب مورد", "suppliers": suppliers_qs,
        "supplier": supplier, "st": st, "d1": d1, "d2": d2, "links": links, "table": table, "tt": tt})


@staff_member_required
def purchase_return_print(request, pk):
    """إذن مرتجع المورد للطباعة"""
    from .models import PurchaseReturn
    from .pos_views import SHOP_NAME
    if not request.user.has_perm("trade.view_purchasereturn"):
        raise PermissionDenied
    ret = get_object_or_404(PurchaseReturn.objects.select_related("supplier"), pk=pk)
    rows = [{"code": i.variant.model.code, "name": i.variant.model.name, "category": i.variant.model.get_category_display(),
             "color": i.variant.color, "size": i.variant.size, "qty": i.quantity, "price": i.unit_cost,
             "total": i.quantity * i.unit_cost} for i in ret.items.select_related("variant__model")]
    return render(request, "trade/purchase_return_print.html", {
        "ret": ret, "rows": rows, "pieces": sum(r["qty"] for r in rows),
        "total": sum((r["total"] for r in rows), Decimal("0")), "shop_name": SHOP_NAME})
