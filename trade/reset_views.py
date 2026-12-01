"""صفحة "مسح بيانات التجربة" للأدمن (superuser) بس: بتمسح البيانات وتسيب المستخدمين والصلاحيات والإعدادات.
التأكيد: كلمة السر بتاعة الأدمن + يكتب كلمة "امسح" بإيده. المنطق نفسه في `reset.py`."""
from django.contrib import admin, messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render

from .notify import log_event
from .reset import ResetError, preview, reset_data

CONFIRM_WORD = "امسح"


@staff_member_required
def reset_data_page(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    keep_parties = bool(request.POST.get("keep_parties")) if request.method == "POST" else False
    if request.method == "POST":
        errors = []
        if not request.user.check_password(request.POST.get("password") or ""):
            errors.append("كلمة السر غلط")
        if (request.POST.get("confirm") or "").strip() != CONFIRM_WORD:
            errors.append(f'لازم تكتب كلمة "{CONFIRM_WORD}" بالظبط')
        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            try:
                total, gone, path = reset_data(keep_parties)
            except ResetError as e:
                messages.error(request, str(e))
            else:
                log_event(f"🧹 اتمسحت بيانات التجربة ({total} سجل)"
                          + (" — العملاء والموردين فضلوا" if keep_parties else ""), user=request.user)
                messages.success(request, f"تم المسح: {total} سجل و{gone} ملف. "
                                          f"النسخة الاحتياطية اتحفظت في {path.name} (لو احتجت ترجع).")
                return redirect("reset_data")
    rows = preview(False)
    return render(request, "trade/reset_data.html", {
        **admin.site.each_context(request), "title": "مسح بيانات التجربة", "rows": rows,
        "total": sum(n for _, n in rows), "confirm_word": CONFIRM_WORD, "keep_parties": keep_parties,
    })
