import hmac
import json

from django.contrib import admin
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import user_passes_test
from django.core import signing
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import ActivityLog
from .notify import chat_for, config, read_photo


def _key_ok(request):
    key = config()["FEED_KEY"]
    given = request.headers.get("X-Feed-Key", "")
    return bool(key) and hmac.compare_digest(given, key)


@staff_member_required
@user_passes_test(lambda u: u.is_superuser, login_url="/admin/login/")
def activity(request):
    q = request.GET.get("q", "").strip()
    qs = ActivityLog.objects.all()
    if q:
        qs = qs.filter(text__icontains=q) | ActivityLog.objects.filter(user_name__icontains=q)
    cfg = config()
    if cfg["TOKEN"] and cfg["CHAT_ID"]:
        mode = "إرسال مباشر من السيرفر"
    elif cfg["FEED_KEY"]:
        mode = "عن طريق الناقل (telegram_forwarder.py)"
    else:
        mode = "غير مُعدّ (السجل شغال بس من غير تليجرام)"
    context = {
        **admin.site.each_context(request),
        "title": "سجل النشاط",
        "events": qs.order_by("-id")[:200],
        "pending": ActivityLog.objects.filter(sent=False).count(),
        "mode": mode,
        "q": q,
    }
    return render(request, "trade/activity.html", context)


@csrf_exempt
@require_GET
def activity_feed(request):
    """الناقل بيسحب الأحداث اللي لسه ما اتبعتتش (بمفتاح سري)"""
    if not _key_ok(request):
        return JsonResponse({"error": "forbidden"}, status=403)
    events = ActivityLog.objects.filter(sent=False).order_by("id")[:30]
    cfg = config()
    out = []
    for e in events:
        url = photo_link(request, e) if e.photo else ""
        out.append({"id": e.id, "message": e.message + (f"\n📷 الصورة: {url}" if url else ""),
                    "audience": e.audience, "chat_id": chat_for(e.audience, cfg) if e.audience else "",
                    "photo_url": url})
    return JsonResponse({"events": out})


PHOTO_SALT = "activity-photo"


def photo_link(request, event):
    """رابط موقّع لصورة الحدث (للناقل/تليجرام). صالح 7 أيام ومن غير تسجيل دخول"""
    token = signing.dumps(event.pk, salt=PHOTO_SALT)
    return request.build_absolute_uri(reverse("activity_photo", args=[token]))


@require_GET
def activity_photo(request, token):
    try:
        pk = signing.loads(token, salt=PHOTO_SALT, max_age=60 * 60 * 24 * 7)
    except signing.BadSignature:
        raise Http404
    ev = ActivityLog.objects.filter(pk=pk).exclude(photo="").first()
    content = read_photo(ev.photo) if ev else None
    if content is None:
        raise Http404
    resp = HttpResponse(content, content_type="image/jpeg")
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


@csrf_exempt
@require_POST
def activity_ack(request):
    """الناقل بيأكد إنه بعت الأحداث دي"""
    if not _key_ok(request):
        return JsonResponse({"error": "forbidden"}, status=403)
    try:
        ids = [int(i) for i in json.loads(request.body).get("ids", [])]
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "bad request"}, status=400)
    updated = ActivityLog.objects.filter(id__in=ids).update(sent=True)
    return JsonResponse({"ok": True, "updated": updated})
