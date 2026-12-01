"""ملصقات الباركود: ملصق لكل قطعة (مقاس/لون) عليه باركود الصنف Code128.

نوعين طباعة:
- طابعة ملصقات حرارية: كل ملصق في صفحة لوحده بمقاس الملصق (50×30 / 40×25 / 38×25).
- ورق استيكر A4 على برنتر عادي (`SHEETS`): 44 ملصق 48.5×25.4 مم (4 عرض × 11 طول، بينهم 1 مم).
  ينفع تبدأ من ملصق رقم كذا (لو الورقة مستعمل منها حتة)، وتزق الطباعة يمين/شمال/فوق/تحت بالمللي
  لو البرنتر بيطبع مزحوح شوية.
"""
import io

from reportlab.graphics.barcode import code128
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from .pdf_export import ar

SIZES = {"50x30": (50, 30), "40x25": (40, 25), "38x25": (38, 25)}

# ورق A4: مقاس الملصق والعدد والمسافة بين الملصقات (مم). الهوامش بتتحسب عشان الشبكة تبقى في النص.
SHEETS = {
    "a4-44": {"label": "ورق A4 استيكر — 44 ملصق (48.5×25.4 مم، 4×11)",
              "w": 48.5, "h": 25.4, "cols": 4, "rows": 11, "gap_x": 1.0, "gap_y": 1.0},
}


def _fit_barcode(value, max_w, height):
    """يختار عرض الخط بحيث الباركود يدخل في الملصق"""
    width = 0.5
    while True:
        bc = code128.Code128(value, barWidth=width * mm, barHeight=height, humanReadable=True, fontSize=7)
        if bc.width <= max_w or width <= 0.2:
            return bc
        width -= 0.03


def _draw_label(pdf, x, y, W, H, v, bc, show_price, shop):
    """بيرسم ملصق واحد ركنه الشمال تحت عند (x, y)"""
    small = H < 30 * mm
    top = y + H
    pdf.setFont("AR-B", 6.5 if small else 7.5)
    pdf.drawString(x + 2 * mm, top - 4 * mm, shop)
    pdf.drawRightString(x + W - 2 * mm, top - 4 * mm, ar(v.model.name)[:30 if small else 34])
    pdf.setFont("AR", 7 if small else 8)
    pdf.drawRightString(x + W - 2 * mm, top - (7.5 if small else 8.5) * mm,
                        ar(" / ".join(t for t in (v.size, v.color) if t)))
    # كود الصنف دايماً مكتوب، والسعر بس لو اتطلب
    code = v.model.code + (f" · {v.sale_price:,.0f} EGP" if show_price and v.sale_price else "")
    pdf.setFont("AR-B", 8 if small else 9)
    pdf.drawString(x + 2 * mm, top - (7.5 if small else 8.5) * mm, ar(code))
    bc.drawOn(pdf, x + (W - bc.width) / 2, y + 3.8 * mm)


def labels_pdf(entries, size="50x30", show_price=True, shop="SPIRIT", start=1, offset_x=0.0, offset_y=0.0):
    """entries = [(variant, عدد النسخ)]. size = مفتاح من SIZES (حراري) أو SHEETS (ورق A4).
    start/offset_x/offset_y للورق بس: أول ملصق فاضي في الورقة، وزق الطباعة بالمللي (يمين + / فوق +)."""
    if size in SHEETS:
        return _sheet_pdf(entries, SHEETS[size], show_price, shop, start, offset_x, offset_y)
    w, h = SIZES.get(size, SIZES["50x30"])
    W, H = w * mm, h * mm
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=(W, H))
    pdf.setTitle(f"ملصقات باركود {shop}")
    for v, copies in entries:
        bc = _fit_barcode(v.barcode, W - 4 * mm, (8.5 if h < 30 else 12) * mm)
        for _ in range(copies):
            _draw_label(pdf, 0, 0, W, H, v, bc, show_price, shop)
            pdf.showPage()
    pdf.save()
    return buf.getvalue()


def _sheet_pdf(entries, sheet, show_price, shop, start, offset_x, offset_y):
    W, H = sheet["w"] * mm, sheet["h"] * mm
    cols, rows = sheet["cols"], sheet["rows"]
    gx, gy = sheet["gap_x"] * mm, sheet["gap_y"] * mm
    PW, PH = A4
    left = (PW - (cols * W + (cols - 1) * gx)) / 2 + offset_x * mm
    top = (PH + (rows * H + (rows - 1) * gy)) / 2 + offset_y * mm     # حافة الصف الأول من فوق
    per_page = cols * rows
    slot = max(1, min(int(start or 1), per_page)) - 1                   # الخانات اللي قبل كده متشالة
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    pdf.setTitle(f"ملصقات باركود {shop}")
    drawn = False
    for v, copies in entries:
        bc = _fit_barcode(v.barcode, W - 4 * mm, 8.5 * mm)
        for _ in range(copies):
            if slot == per_page:
                pdf.showPage()
                slot = 0
            r, c = divmod(slot, cols)
            x = left + c * (W + gx)                                     # من الشمال لليمين زي ما الورقة متقطعة
            y = top - (r + 1) * H - r * gy
            _draw_label(pdf, x, y, W, H, v, bc, show_price, shop)
            slot += 1
            drawn = True
    if drawn:
        pdf.showPage()
    pdf.save()
    return buf.getvalue()
