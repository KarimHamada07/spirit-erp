"""سجل النشاط + إرساله لتليجرام.

كل حدث مهم في النظام بيتسجل في جدول ActivityLog (جوه نفس العملية، فلو العملية فشلت
الحدث ما يتسجلش). بعدها:
  - لو التوكن موجود على السيرفر (حساب مدفوع): بيتبعت لتليجرام فوراً.
  - لو مش موجود (حساب مجاني): بيستنى الناقل telegram_forwarder.py اللي بيسحبه
    ويبعته من جهاز عنده إنترنت كامل.
"""
import json
import logging
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

SHOW_PROFIT = True   # اجعلها False لو مش عايز الربح يظهر في الرسائل
LOW_STOCK = 5
CONFIG_FILE = os.path.expanduser("~/.telegram_bot")

_current_user = ContextVar("trade_current_user", default=None)
_current_ip = ContextVar("trade_current_ip", default="")
_muted = ContextVar("trade_notify_muted", default=False)
_blocked_until = 0.0


# ---------------------------------------------------------------- الإعدادات
def config():
    """TOKEN و CHAT_ID و FEED_KEY: من متغيرات البيئة أو من الملف ~/.telegram_bot"""
    cfg = {
        "TOKEN": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "CHAT_ID": os.environ.get("TELEGRAM_CHAT_ID", ""),
        "FEED_KEY": os.environ.get("TELEGRAM_FEED_KEY", ""),
        # اختياري: شات المحاسب لتذكيرات التحصيل (لو مش موجود بتروح للشات العام)
        "ACCOUNTANT_CHAT_ID": os.environ.get("TELEGRAM_ACCOUNTANT_CHAT_ID", ""),
        # اختياري: شات خاص (بتاع صاحب الشغل) تتبعتله النسخة الاحتياطية كل ليلة. فاضي = النسخة بتفضل على السيرفر بس
        "BACKUP_CHAT_ID": os.environ.get("TELEGRAM_BACKUP_CHAT_ID", ""),
    }
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip().upper()
                if key in cfg and not cfg[key]:
                    cfg[key] = value.strip()
    except OSError:
        pass
    return cfg


# ---------------------------------------------------------------- المستخدم الحالي
class CurrentUserMiddleware:
    """يحفظ المستخدم الحالي عشان يظهر في الرسالة مين عمل الخطوة"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _current_user.set(getattr(request, "user", None))
        ip_token = _current_ip.set(client_ip(request))
        try:
            return self.get_response(request)
        finally:
            _current_user.reset(token)
            _current_ip.reset(ip_token)


def client_ip(request):
    fwd = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
    return fwd or request.META.get("REMOTE_ADDR", "") or ""


def current_actor():
    """(المستخدم، الـ IP) بتوع الطلب الحالي، لو فيه"""
    user = _current_user.get()
    if user is not None and not getattr(user, "is_authenticated", False):
        user = None
    return user, _current_ip.get()


# ---------------------------------------------------------------- التسجيل والإرسال
def send_telegram(token, chat_id, text, api_base=None):
    base = api_base or os.environ.get("TELEGRAM_API", "https://api.telegram.org")
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text[:4000],
        "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(f"{base}/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok")), body.get("description", "")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("description", str(e))
        except Exception:
            detail = str(e)
        return False, f"HTTP {e.code}: {detail}"
    except Exception as e:  # شبكة، بروكسي، timeout...
        return False, str(e)


def _send_file(token, method, field, chat_id, name, content, caption="", api_base=None, timeout=60):
    """يرفع ملف لتليجرام (sendDocument / sendPhoto). بيرجع (نجح؟، تفاصيل)"""
    import mimetypes
    import uuid
    base = api_base or os.environ.get("TELEGRAM_API", "https://api.telegram.org")
    boundary = uuid.uuid4().hex
    parts = []
    for key, val in (("chat_id", str(chat_id)), ("caption", caption[:1000])):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{val}\r\n'.encode())
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                 f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"{base}/bot{token}/{method}", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok")), body.get("description", "")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("description", str(e))
        except Exception:
            detail = str(e)
        return False, f"HTTP {e.code}: {detail}"
    except Exception as e:
        return False, str(e)


def send_document(token, chat_id, path, caption="", api_base=None):
    """يبعت ملف (النسخة الاحتياطية) لتليجرام. بيرجع (نجح؟، تفاصيل)"""
    with open(path, "rb") as f:
        content = f.read()
    return _send_file(token, "sendDocument", "document", chat_id, os.path.basename(path), content, caption, api_base)


def send_photo(token, chat_id, content, caption="", api_base=None):
    """يبعت صورة (صورة البصمة) مع الكلام تحتها"""
    return _send_file(token, "sendPhoto", "photo", chat_id, "photo.jpg", content, caption, api_base, timeout=20)


def read_photo(name):
    """بايتات الصورة المرفقة بالحدث من private_media (أو None لو مش موجودة)"""
    if not name:
        return None
    from .models import private_storage
    try:
        with private_storage().open(name, "rb") as f:
            return f.read()
    except (FileNotFoundError, OSError, ValueError):
        return None


def _deliver(cfg, ev):
    """يبعت حدث واحد: بالصورة لو ليه صورة، وإلا رسالة عادية"""
    chat = chat_for(ev.audience, cfg)
    content = read_photo(ev.photo)
    if content is None:
        return send_telegram(cfg["TOKEN"], chat, ev.message)
    msg = ev.message
    ok, detail = send_photo(cfg["TOKEN"], chat, content, msg if len(msg) <= 1000 else msg[:990] + "…")
    if not ok:                     # الصورة مارضيتش تتبعت: على الأقل الكلام يوصل
        return send_telegram(cfg["TOKEN"], chat, msg)
    if len(msg) > 1000:
        send_telegram(cfg["TOKEN"], chat, msg)
    return ok, detail


def deliver_pending():
    """إرسال مباشر (لو التوكن موجود على السيرفر). لو فشل بنوقف دقيقة عشان ما نبطّئش الموقع."""
    global _blocked_until
    try:
        cfg = config()
        if not cfg["TOKEN"] or not cfg["CHAT_ID"]:
            return  # وضع الناقل
        if time.time() < _blocked_until:
            return
        from .models import ActivityLog
        for ev in ActivityLog.objects.filter(sent=False).order_by("id")[:20]:
            ok, detail = _deliver(cfg, ev)
            if not ok:
                _blocked_until = time.time() + 60
                logger.warning("telegram send failed: %s", detail)
                return
            ev.sent = True
            ev.save(update_fields=["sent"])
    except Exception:
        logger.exception("deliver_pending failed")


def chat_for(audience, cfg=None):
    """الشات اللي الرسالة تروحله: المحاسب له شات خاص لو متحدد"""
    cfg = cfg or config()
    if audience == "accountant" and cfg["ACCOUNTANT_CHAT_ID"]:
        return cfg["ACCOUNTANT_CHAT_ID"]
    return cfg["CHAT_ID"]


class muted:
    """جوه الـ with ده log_event مش بيسجل حاجة (للاستيراد بالجملة: رسالة واحدة بدل ألف)"""

    def __enter__(self):
        self._token = _muted.set(True)

    def __exit__(self, *exc):
        _muted.reset(self._token)


def actor_name(user):
    """مين عمل الخطوة، بشكل يتقري: "خالد محمد (khaled) — سيلز" """
    full = (user.get_full_name() or "").strip()
    uname = user.get_username()
    name = f"{full} ({uname})" if full and full != uname else uname
    if user.is_superuser:
        role = "الأدمن"
    else:
        role = "، ".join(user.groups.values_list("name", flat=True)[:2])
    return f"{name} — {role}" if role else name


def log_event(text, user=None, audience="", actor="", photo=""):
    """يسجل حدث ومين عمله. عمره ما يكسر العملية الأصلية. audience="accountant" = تذكير للمحاسب.
    actor: اسم بيتكتب بدل المستخدم (زي "عميل من الموقع"). من غير مستخدم ولا actor = "السيستم (تلقائي)".
    photo: اسم صورة في private_media (صورة البصمة) بتتبعت مع الرسالة."""
    if _muted.get():
        return
    try:
        from .models import ActivityLog
        user = user or _current_user.get()
        if actor:
            name = actor
        elif user is not None and getattr(user, "is_authenticated", False):
            name = actor_name(user)
        elif user is not None:          # طلب من غير تسجيل دخول (الموقع أو رابط عميل)
            name = "زائر / عميل"
        else:                           # أمر مجدول (nightly وغيره) أو حاجة تلقائية
            name = "السيستم (تلقائي)"
        with transaction.atomic():
            ActivityLog.objects.create(text=text, user_name=name[:150], audience=audience, photo=photo or "")
            if random.random() < 0.01:  # تنظيف الأحداث القديمة المرسلة
                ActivityLog.objects.filter(
                    sent=True,
                    created_at__lt=timezone.now() - timedelta(days=90)).delete()
        transaction.on_commit(deliver_pending)
    except Exception:
        logger.exception("log_event failed")


# ---------------------------------------------------------------- صياغة الرسائل
def fmt(n):
    return f"{Decimal(n):,.2f}"


def sale_text(inv):
    kind = "آجل" if inv.payment_type == "credit" else "نقدي"
    lines = [f"🧾 فاتورة بيع #{inv.pk} — {kind}"]
    if inv.customer_id:
        lines.append(f"العميل: {inv.customer.name}")
    for i in inv.items.select_related("variant__model"):
        lines.append(f"• {i.variant} × {i.quantity} @ {fmt(i.unit_price)}")
    total = f"الإجمالي: {fmt(inv.total)}"
    if inv.discount:
        pct = f" = {inv.discount_percent.normalize():f}%" if inv.discount_percent else ""
        total += f" (خصم {fmt(inv.discount)}{pct})"
    lines.append(total)
    if SHOW_PROFIT:
        lines.append(f"الربح: {fmt(inv.profit)}")
    if inv.payment_type == "credit":
        lines.append("⏳ آجل على حساب العميل")
    return "\n".join(lines)


def purchase_text(inv):
    lines = [f"📦 توريد #{inv.pk} — {inv.supplier}"]
    for i in inv.items.select_related("variant__model"):
        lines.append(f"• {i.variant} × {i.quantity} @ {fmt(i.unit_cost)}")
    lines.append(f"الإجمالي: {fmt(inv.total)}")
    lines.append("تم تأكيد الاستلام وتحديث المخزون")
    return "\n".join(lines)


def payment_text(p):
    from .models import Customer
    c = Customer.objects.with_balance().get(pk=p.customer_id)
    line = f"💰 دفعة تسديد {fmt(p.amount)} من {c.name} ({p.get_method_display()})"
    if p.invoice_id:
        line += f" على فاتورة #{p.invoice_id}"
    return f"{line}\nالمتبقي عليه: {fmt(c.balance)}"


def online_created_text(o):
    lines = [f"🛍 أوردر أونلاين جديد #{o.pk} — {o.get_status_display()}",
             f"العميل: {o.customer_name} — {o.phone}"]
    if o.address:
        lines.append(f"العنوان: {o.address}")
    for i in o.items.select_related("variant__model"):
        lines.append(f"• {i.variant} × {i.quantity} @ {fmt(i.unit_price)}")
    lines.append(f"المطلوب تحصيله: {fmt(o.total_to_collect)}")
    return "\n".join(lines)


def online_status_text(o, old_status):
    labels = dict(o.STATUS_CHOICES)
    icon = {"shipped": "🚚", "collected": "✅", "returned": "↩️"}.get(o.status, "🔄")
    lines = [f"{icon} أوردر أونلاين #{o.pk} ({o.customer_name}): "
             f"{labels[old_status]} ➜ {labels[o.status]}"]
    if o.status == o.COLLECTED:
        lines.append(f"تم تحصيل: {fmt(o.total_to_collect)}")
        if SHOW_PROFIT:
            lines.append(f"الربح: {fmt(o.profit)}")
    if o.status == o.RETURNED:
        lines.append("الكميات رجعت للمخزن")
    return "\n".join(lines)


def sale_return_text(ret):
    lines = [f"↩️ مرتجع بيع #{ret.pk} — فاتورة #{ret.invoice_id}"]
    for i in ret.items.select_related("sale_item__variant__model"):
        lines.append(f"• {i.sale_item.variant} × {i.quantity}")
    lines.append(f"قيمة المرتجع: {fmt(ret.total)}")
    if ret.reason:
        lines.append(f"السبب: {ret.reason}")
    lines.append("الكميات رجعت للمخزن")
    return "\n".join(lines)


def purchase_return_text(ret):
    lines = [f"↩️ مرتجع توريد #{ret.pk} — {ret.supplier}"]
    for i in ret.items.select_related("variant__model"):
        lines.append(f"• {i.variant} × {i.quantity} @ {fmt(i.unit_cost)}")
    lines.append(f"قيمة المرتجع: {fmt(ret.total)}")
    if ret.reason:
        lines.append(f"السبب: {ret.reason}")
    return "\n".join(lines)


def transfer_text(t):
    line = f"🔄 تحويل {fmt(t.amount)} من {t.from_box} إلى {t.to_box}"
    if t.note:
        line += f"\nملاحظة: {t.note}"
    return line


def supplier_payment_text(p):
    if p.kind == "refund":
        line = f"↩️ استرداد من المورد {p.supplier} — {fmt(p.amount)} في {p.box}"
    else:
        line = f"💳 تسديد مورد {p.supplier} — {fmt(p.amount)} من {p.box}"
    b = p.supplier.balance
    line += f"\nرصيده: {'ليه عندنا' if b > 0 else 'لينا عنده' if b < 0 else 'خالص'} {fmt(abs(b))}"
    if p.notes:
        line += f"\nملاحظة: {p.notes}"
    return line


# أسماء الموديلات بالعربي للرسايل (بدل أسماء Django الإنجليزي)
MODEL_AR = {
    "clothingmodel": "موديل", "variant": "صنف", "supplier": "مورد", "customer": "عميل",
    "seller": "بائع", "commissionrate": "نسبة عمولة", "user": "مستخدم", "group": "صلاحيات",
    "saleinvoice": "فاتورة بيع", "purchaseinvoice": "فاتورة شراء", "payment": "دفعة",
    "onlineorder": "طلب أونلاين", "expense": "مصروف", "custodydeposit": "إيداع عهدة",
    "custodysettlement": "تصفية عهدة", "cashbox": "خزنة", "cashentry": "حركة خزنة",
    "cashtransfer": "تحويل", "supplierpayment": "تسديد مورد",
    "salereturn": "مرتجع بيع", "purchasereturn": "مرتجع توريد",
    "workplace": "مكان شغل", "attendance": "بصمة",
    "custodyholder": "صاحب عهدة", "custodyclearance": "تصفية عهدة شخص",
}


def model_ar(model_name, fallback=""):
    return MODEL_AR.get((model_name or "").lower(), fallback or model_name or "")
