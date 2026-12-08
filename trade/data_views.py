"""صفحة الاستيراد والتصدير بـ Excel"""
import secrets

from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .data_io import SPECS, RowError, preview, read_rows, run_import, template_xlsx
from .exports import XLSX_TYPE

MAX_UPLOAD = 5 * 1024 * 1024
SESSION_KEY = "data_import"


def _spec(key):
    spec = SPECS.get(key)
    if spec is None:
        raise Http404
    return spec


def _can_import(user, spec):
    return user.has_perm("trade.import_data") and user.has_perm(spec.perm_add)


@staff_member_required
def data_center(request):
    cards = [{"spec": s, "can_view": request.user.has_perm(s.perm_view),
              "can_import": _can_import(request.user, s)}
             for s in SPECS.values()]
    cards = [c for c in cards if c["can_view"]]
    if not cards:
        raise PermissionDenied
    return render(request, "trade/data_center.html", {
        **admin.site.each_context(request), "title": "استيراد وتصدير البيانات", "cards": cards})


@staff_member_required
def data_file(request, key, kind):
    """kind = template (فورم فاضي) أو export (البيانات الحالية بنفس الشكل)"""
    spec = _spec(key)
    if not request.user.has_perm(spec.perm_view):
        raise PermissionDenied
    with_data = kind == "export"
    resp = HttpResponse(template_xlsx(spec, with_data=with_data), content_type=XLSX_TYPE)
    name = f"{key}_{'data_' + timezone.localdate().isoformat() if with_data else 'template'}.xlsx"
    resp["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp


@staff_member_required
@require_POST
def data_upload(request, key):
    spec = _spec(key)
    if not _can_import(request.user, spec):
        raise PermissionDenied
    f = request.FILES.get("file")
    if f is None:
        messages.error(request, "اختار ملف Excel")
        return redirect("data_center")
    if f.size > MAX_UPLOAD:
        messages.error(request, "الملف أكبر من 5 ميجا. قسّمه على أكتر من ملف.")
        return redirect("data_center")
    try:
        rows = read_rows(spec, f)
    except RowError as e:
        messages.error(request, str(e))
        return redirect("data_center")
    token = secrets.token_urlsafe(8)
    request.session[SESSION_KEY] = {"token": token, "key": key, "rows": rows,
                                    "filename": f.name[:100]}
    return redirect("data_preview", token=token)


def _pending(request, token):
    data = request.session.get(SESSION_KEY)
    if not data or data.get("token") != token:
        messages.error(request, "الملف ده انتهى. ارفعه تاني.")
        return None
    return data


@staff_member_required
def data_preview(request, token):
    data = _pending(request, token)
    if data is None:
        return redirect("data_center")
    spec = _spec(data["key"])
    if not _can_import(request.user, spec):
        raise PermissionDenied
    result = preview(spec, [tuple(r) for r in data["rows"]])
    counts = {a: sum(1 for r in result if r["action"] == a) for a in ("new", "update", "skip", "error")}
    show = request.GET.get("show", "error" if counts["error"] else "all")
    rows = result if show == "all" else [r for r in result if r["action"] == show]
    return render(request, "trade/data_preview.html", {
        **admin.site.each_context(request), "title": f"معاينة استيراد {spec.title}",
        "spec": spec, "token": token, "filename": data["filename"], "counts": counts,
        "rows": rows[:1000], "hidden": max(0, len(rows) - 1000), "show": show})


@staff_member_required
@require_POST
def data_confirm(request, token):
    data = _pending(request, token)
    if data is None:
        return redirect("data_center")
    spec = _spec(data["key"])
    if not _can_import(request.user, spec):
        raise PermissionDenied
    try:
        counts = run_import(spec, [tuple(r) for r in data["rows"]], request.user)
    except RowError as e:
        messages.error(request, str(e))
        return redirect("data_preview", token=token)
    request.session.pop(SESSION_KEY, None)
    messages.success(request, f"تم استيراد {spec.title}: {counts['new']} جديد، {counts['update']} اتحدّث"
                     + (f"، {counts['skip']} كان موجود" if counts["skip"] else ""))
    return redirect("data_center")


# ---------------------------------------------------------------- حساب مورد/عميل قديم (تاريخ بالتفصيل)
@staff_member_required
def supplier_history(request):
    return _history_page(request, "supplier")


@staff_member_required
def customer_history(request):
    return _history_page(request, "customer")


def _history_page(request, kind):
    """رفع شيت حساب قديم ← معاينة ← تأكيد. المورد: البضاعة بتدخل المخزن بسعر الشراء كتكلفة.
    العميل: فواتير بيع آجل والبضاعة بتخرج من المخزن. الدفعات في الاتنين بتنزل من شيت حركة الخزنة."""
    from django.core.exceptions import ValidationError

    from . import history_import as hi
    from .models import Customer, Supplier
    from .notify import log_event
    if not request.user.has_perm("trade.import_data"):
        raise PermissionDenied
    sup = kind == "supplier"
    page = "supplier_history" if sup else "customer_history"
    Party = Supplier if sup else Customer
    label = "المورد" if sup else "العميل"
    key = page
    data, name = request.session.get(key), request.session.get(key + "_name", "")
    with_pay = bool(request.session.get(key + "_pay"))
    if request.method == "POST":
        step = request.POST.get("step")
        if step == "upload":
            f = request.FILES.get("file")
            name = " ".join(request.POST.get("party", "").split())
            if not f or not name:
                messages.error(request, f"اكتب اسم {label} واختار الملف")
                return redirect(page)
            try:
                data = hi.parse(f)
            except ValidationError as e:
                messages.error(request, " ".join(e.messages))
                return redirect(page)
            request.session[key], request.session[key + "_name"] = data, name
            request.session[key + "_pay"] = bool(request.POST.get("with_payments"))
            return redirect(page)
        if step == "cancel":
            request.session.pop(key, None)
            return redirect(page)
        if step == "undo":
            party = get_object_or_404(Party, pk=request.POST.get("party_id"))
            if sup:
                n_inv, pieces, n_pay = hi.remove_history(party)
                moved = f" ({pieces} قطعة طلعت من المخزن)" if pieces else ""
            else:
                n_inv, pieces = hi.remove_customer_history(party)
                n_pay, moved = 0, f" ({pieces} قطعة رجعت المخزن)" if pieces else ""
            log_event(f"🗑 اتمسح الحساب القديم لـ{label} {party.name}: {n_inv} فاتورة{moved}"
                      + (f" و{n_pay} دفعة قديمة" if n_pay else ""), user=request.user)
            messages.success(request, f"اتمسح الحساب القديم لـ {party.name}. تقدر ترفعه تاني")
            return redirect(page)
        if step == "confirm" and data:
            t = data["totals"]
            try:
                if sup:
                    party, n_inv, codes = hi.apply(data, name, request.user, with_payments=with_pay)
                    negative = []
                else:
                    party, n_inv, codes, negative = hi.apply_customer(data, name, request.user, with_payments=with_pay)
            except ValidationError as e:
                messages.error(request, " ".join(e.messages))
                return redirect(page)
            request.session.pop(key, None)
            what = ("فاتورة توريد", "ودخلت المخزن بسعر الشراء كتكلفة") if sup else ("فاتورة بيع آجل", "وخرجت من المخزن")
            log_event(f"📥 اتسجّل الحساب القديم لـ{label} {party.name}: {n_inv} {what[0]} ({t['pieces']} قطعة بـ "
                      f"{float(t['goods']):,.2f}) {what[1]}"
                      + (f"\nو{len(data['payments'])} دفعة ({float(t['paid']):,.2f}) على الحساب من غير ما تلمس الخزن"
                         if with_pay and data["payments"] else "")
                      + (f"\nأصناف اتكوّدت: {'، '.join(codes)}" if codes else "")
                      + (f"\n⚠️ رصيدها بقى بالسالب (محتاج جرد): {'، '.join(negative)}" if negative else ""),
                      user=request.user)
            if sup:
                messages.success(request, f"تمام: اتسجّل حساب {party.name} بالتفصيل. رصيده دلوقتي {party.balance:,.2f}")
                return redirect(reverse("supplier_statement_page") + f"?supplier={party.pk}")
            bal = Customer.objects.with_balance().get(pk=party.pk).balance
            messages.success(request, f"تمام: اتسجّل حساب {party.name} بالتفصيل. مديونيته دلوقتي {bal:,.2f}")
            if negative:
                messages.warning(request, "الأصناف دي رصيدها في المخزن بقى بالسالب (اتباع أكتر من اللي اتسجل وارد)، "
                                          "هتتظبط بالجرد: " + "، ".join(negative))
            return redirect("customer_detail", party.pk)
    ctx = {**admin.site.each_context(request), "data": data, "name": name, "kind": kind, "label": label,
           "with_pay": with_pay,
           "title": "استيراد حساب مورد قديم" if sup else "استيراد حساب عميل قديم",
           "parties": Party.objects.order_by("name").values_list("name", flat=True), "lump": hi.LUMP_SIZE,
           "headers": hi.HEADERS, "history": hi.history_suppliers() if sup else hi.history_customers()}
    if data:
        ctx.update(existing=(hi.find_supplier if sup else hi.find_customer)(name), new_codes=hi.new_codes(data))
    return render(request, "trade/supplier_history.html", ctx)


# ---------------------------------------------------------------- فواتير بيع ورقية لعميل (ملف لكل فاتورة)
@staff_member_required
def invoice_import(request):
    """تختار العميل المتكوّد ← ترفع فواتيره Excel كلها مرة واحدة (شيت لكل فاتورة، وينفع كذا ملف) ← معاينة ← تأكيد.
    الفواتير كلها بتتسجل على العميل ده آجل، والبضاعة بتخرج من المخزن."""
    from django.core.exceptions import ValidationError

    from . import history_import as hi
    from .models import Customer
    from .notify import log_event
    if not request.user.has_perm("trade.import_data"):
        raise PermissionDenied
    key = "invoice_import"
    data = request.session.get(key)
    customer = Customer.objects.filter(pk=request.session.get(key + "_customer") or 0).first() if data else None
    if request.method == "POST":
        step = request.POST.get("step")
        if step == "upload":
            files = request.FILES.getlist("files")
            customer = Customer.objects.filter(pk=request.POST.get("customer") or 0).first()
            if customer is None:
                messages.error(request, "اختار العميل الأول (لو مش متكوّد كوّده من \"تكويد عميل\")")
                return redirect(key)
            if not files:
                messages.error(request, "اختار ملفات الفواتير")
                return redirect(key)
            if len(files) > 200:
                messages.error(request, "أقصى عدد 200 ملف في المرة")
                return redirect(key)
            try:
                parsed = hi.parse_invoices(files)
            except Exception:                                  # أي ملف غريب: رسالة بدل 500
                import logging
                logging.getLogger(__name__).exception("invoice import parse failed")
                messages.error(request, "مقدرتش أقرا الملفات دي. اتأكد إنها Excel (xlsx) بشكل الفاتورة، أو ابعتها للمسؤول")
                return redirect(key)
            request.session[key], request.session[key + "_customer"] = parsed, customer.pk
            return redirect(key)
        if step == "cancel":
            request.session.pop(key, None)
            return redirect(key)
        if step == "confirm" and data and customer:
            try:
                done, skipped, _new, codes = hi.apply_invoices(data, request.user, customer=customer)
            except ValidationError as e:
                messages.error(request, " ".join(e.messages))
                return redirect(key)
            request.session.pop(key, None)
            bal = Customer.objects.with_balance().get(pk=customer.pk).balance
            log_event(f"🧾 اتسجّل {len(done)} فاتورة بيع للعميل {customer.name} من ملفات Excel (آجل، والبضاعة خرجت من "
                      f"المخزن) — مديونيته دلوقتي {bal:,.2f}"
                      + (f"\nاتخطّى {len(skipped)} فاتورة متسجلة قبل كده" if skipped else "")
                      + (f"\nأصناف اتكوّدت: {'، '.join(codes)}" if codes else ""), user=request.user)
            messages.success(request, f"اتسجّل {len(done)} فاتورة على {customer.name}، ومديونيته دلوقتي {bal:,.2f}"
                             + (f". اتخطّى {len(skipped)} متسجلين قبل كده ({'، '.join(skipped)})" if skipped else ""))
            return redirect("customer_detail", customer.pk)
    ctx = {**admin.site.each_context(request), "title": "استيراد فواتير بيع", "data": data, "customer": customer,
           "lump": hi.LUMP_SIZE, "customers": Customer.objects.order_by("name").values_list("pk", "name")}
    if data and customer:
        for inv in data["invoices"]:
            inv["other_name"] = bool(inv["customer"]) and not hi.same_name(inv["customer"], customer.name)
        ctx["new_codes"] = hi.invoice_codes(data)
    return render(request, "trade/invoice_import.html", ctx)
