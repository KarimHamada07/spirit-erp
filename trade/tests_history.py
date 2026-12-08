"""استيراد حساب مورد قديم بالتفصيل: الفواتير والدفعات بتاريخها، من غير ما يلمس المخزن ولا الخزن"""
import io
from datetime import datetime
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from trade.history_import import HEADERS, LUMP_SIZE
from trade.models import CashBox, CashEntry, ClothingModel, PurchaseInvoice, Supplier, SupplierPayment, Variant
from trade.roles import ROLE_ACCOUNTS_MANAGER, ROLE_WAREHOUSE_MANAGER
from trade.statements import supplier_statement
from trade.tests_hr import login


def sheet(rows):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADERS[:-1] + ["ملاحظات "])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = "factory.xlsx"
    return buf


ROWS = [
    [datetime(2026, 7, 20), None, "دفعة", None, None, None, 679354, "خيط"],
    [datetime(2026, 9, 22), "A1008", "تريكو موهير بولو", 92, 450, 41400, None, None],
    [datetime(2026, 9, 22), "A1008", "تريكو موهير بولو", 92, 450, 41400, None, None],
    [datetime(2026, 9, 22), "F2004", "تريكو LV", 120, 410, 49200, None, None],
    [datetime(2026, 10, 1), None, "دفعة", None, None, None, 50000, "نقدى"],
    [datetime(2026, 11, 26), "F2004", "تريكو LV", 41, 410, 16810, None, None],
]


class SupplierHistoryImportTests(TestCase):
    def setUp(self):
        self.u, self.c = login("boss", ROLE_ACCOUNTS_MANAGER)
        self.url = reverse("supplier_history")
        existing = ClothingModel.objects.create(name="تريكو LV", code="F2004")
        self.v = Variant.objects.create(model=existing, size="L", color="أسود")

    def test_import_goods_into_stock(self):
        cash_before = CashEntry.objects.count()
        r = self.c.post(self.url, {"step": "upload", "party": "مصنع النور", "file": sheet(ROWS)})
        self.assertEqual(r.status_code, 302)
        page = self.c.get(self.url).content.decode()
        for t in ("هيتكوّد المورد جديد", "A1008", "345", "مش هتتسجل من هنا"):    # 92+92+120+41 = 345 قطعة
            self.assertIn(t, page)
        self.assertEqual(self.c.post(self.url, {"step": "confirm"}).status_code, 302)
        sup = Supplier.objects.get(name="مصنع النور")
        goods = D(41400 * 2 + 49200 + 16810)
        self.assertEqual(sup.balance, goods)                                         # الدفعات من شيت الخزنة
        self.assertFalse(SupplierPayment.objects.filter(supplier=sup).exists())
        self.assertEqual(CashEntry.objects.count(), cash_before)
        self.assertEqual(PurchaseInvoice.objects.filter(supplier=sup, is_confirmed=True).count(), 2)  # يومين
        a = Variant.objects.get(model__code="A1008", size=LUMP_SIZE)
        f = Variant.objects.get(model__code="F2004", size=LUMP_SIZE)
        self.assertEqual((a.quantity, a.avg_cost), (184, D("450")))                  # دخل المخزن بسعر الشراء
        self.assertEqual(f.quantity, 161)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 0)              # المقاسات التانية زي ما هي
        m = ClothingModel.objects.get(code="A1008")
        self.assertEqual((m.name, m.category, m.unit_cost), ("تريكو موهير بولو", "knitwear", D("450")))
        self.assertEqual(ClothingModel.objects.get(code="F2004").unit_cost, D("410"))
        self.assertTrue(all(m.supplier_id == sup.pk for m in ClothingModel.objects.filter(code__in=["A1008", "F2004"])))
        self.assertEqual(supplier_statement(sup)["totals"]["balance"], goods)
        # مايتسجلش مرتين
        self.c.post(self.url, {"step": "upload", "party": "مصنع  النور", "file": sheet(ROWS)})
        self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(PurchaseInvoice.objects.filter(supplier=sup).count(), 2)
        # امسح وارفع تاني: الكمية بتطلع من المخزن
        self.assertIn("امسح وارفع تاني", self.c.get(self.url).content.decode())
        self.c.post(self.url, {"step": "undo", "party_id": sup.pk})
        self.assertFalse(PurchaseInvoice.objects.filter(supplier=sup).exists())
        self.assertEqual(Variant.objects.get(pk=a.pk).quantity, 0)
        self.c.post(self.url, {"step": "upload", "party": "مصنع النور", "file": sheet(ROWS)})
        self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(Variant.objects.get(pk=a.pk).quantity, 184)

    def test_undo_old_style_import(self):
        """اللي اتسجل بالطريقة القديمة (من غير مخزن ومعاه دفعات على خزنة قبل السيستم) بيتمسح من غير ما يلمس المخزن"""
        from trade.history_import import ARCHIVE_BOX, HISTORY_TAG
        from trade.models import PurchaseItem
        sup = Supplier.objects.create(name="مصنع قديم")
        inv = PurchaseInvoice.objects.create(supplier=sup, date=datetime(2026, 9, 1).date(),
                                             notes=f"{HISTORY_TAG} (من شيت المصنع) — ما دخلش المخزن")
        PurchaseItem.objects.create(invoice=inv, variant=self.v, quantity=10, unit_cost=D("100"))
        PurchaseInvoice.objects.filter(pk=inv.pk).update(is_confirmed=True)
        box = CashBox.objects.create(name=ARCHIVE_BOX, method="cash", is_active=False)
        SupplierPayment.objects.create(supplier=sup, box=box, amount=D("500"), notes="خيط")
        self.c.post(self.url, {"step": "undo", "party_id": sup.pk})
        self.assertFalse(PurchaseInvoice.objects.filter(supplier=sup).exists())
        self.assertFalse(SupplierPayment.objects.filter(supplier=sup).exists())
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 0)
        self.assertEqual(sup.balance, 0)

    def test_errors_and_permission(self):
        bad = ROWS + [[datetime(2026, 11, 27), "F2004", "تريكو LV", 10, 410, 9999, None, None]]
        self.c.post(self.url, {"step": "upload", "party": "مصنع", "file": sheet(bad)})
        page = self.c.get(self.url).content.decode()
        self.assertIn("مش بيساوي الإجمالي", page)
        self.assertNotIn("تأكيد وتسجيل", page)
        _w, wm = login("wm", ROLE_WAREHOUSE_MANAGER)
        self.assertEqual(wm.get(self.url).status_code, 403)


class CustomerHistoryImportTests(TestCase):
    def setUp(self):
        self.u, self.c = login("boss", ROLE_ACCOUNTS_MANAGER)
        # المصنع الأول: البضاعة دخلت المخزن بتكلفتها
        self.c.post(reverse("supplier_history"), {"step": "upload", "party": "المصنع", "file": sheet(ROWS)})
        self.c.post(reverse("supplier_history"), {"step": "confirm"})
        self.url = reverse("customer_history")

    def test_customer_history_sales_out_of_stock(self):
        from trade.models import Customer, Payment, SaleInvoice
        rows = [
            [datetime(2026, 10, 1), "A1008", "تريكو موهير بولو", 100, 600, 60000, None, None],
            [datetime(2026, 10, 1), None, "دفعة", None, None, None, 20000, "نقدى"],
            [datetime(2026, 10, 5), "N4001", "تريكو غرز", 10, 500, 5000, None, None],      # صنف جديد مش من المصنع
        ]
        self.c.post(self.url, {"step": "upload", "party": "تاجر الجملة", "file": sheet(rows)})
        page = self.c.get(self.url).content.decode()
        self.assertIn("هيتكوّد العميل جديد", page)
        r = self.c.post(self.url, {"step": "confirm"})
        cust = Customer.objects.get(name="تاجر الجملة")
        self.assertRedirects(r, reverse("customer_detail", args=[cust.pk]), fetch_redirect_response=False)
        self.assertEqual(Customer.objects.with_balance().get(pk=cust.pk).balance, D("65000"))
        self.assertFalse(Payment.objects.filter(customer=cust).exists())              # الدفعات من شيت الخزنة
        invs = SaleInvoice.objects.filter(customer=cust).order_by("date")
        self.assertEqual([(i.is_confirmed, i.payment_type, i.channel) for i in invs], [(True, "credit", "wholesale")] * 2)
        a = Variant.objects.get(model__code="A1008", size=LUMP_SIZE)
        self.assertEqual(a.quantity, 184 - 100)                                       # خرجت من المخزن
        item = invs[0].items.get()
        self.assertEqual((item.unit_price, item.unit_cost), (D("600"), D("450")))   # المكسب من التكلفة
        self.assertEqual(Variant.objects.get(model__code="N4001").quantity, -10)      # بالسالب لحد الجرد
        page = self.c.get(reverse("customer_detail", args=[cust.pk]))
        self.assertEqual(page.status_code, 200)
        from trade.statements import customer_statement
        self.assertEqual(customer_statement(cust)["totals"]["balance"], D("65000"))
        # امسح وارفع تاني: البضاعة بترجع المخزن
        self.assertIn("امسح وارفع تاني", self.c.get(self.url).content.decode())
        self.c.post(self.url, {"step": "undo", "party_id": cust.pk})
        self.assertFalse(SaleInvoice.objects.filter(customer=cust).exists())
        self.assertEqual(Variant.objects.get(pk=a.pk).quantity, 184)
        self.assertEqual(Customer.objects.with_balance().get(pk=cust.pk).balance, 0)


def invoice_file(client="أ\\ هيثم شرم الشيخ", number="1267", day="3-11-2026", disc=0.1, name="inv.xlsx"):
    """فاتورة بنفس شكل فاتورة المحل: خلايا مدموجة للكود والوصف، وخصم بالنسبة تحت"""
    wb = Workbook()
    ws = wb.active
    ws["D2"], ws["D3"], ws["D4"] = f"Client :   {client}", f"Invoice No. :  {number}", f"Date :  {day}"
    for c, v in zip("ABCDEF", ["CODE", "Discription", "color", "Qty", "Price", "Total"]):
        ws[f"{c}5"] = v
    lines = [("F2003", "تريكو نجمه", "زيتي", 3, 575), (None, None, "ابيض", 3, 575),
             ("K15", "تريكو جاكار", "اسود", 4, 780), (None, None, "بني", 4, 780)]
    for i, (code, desc, color, q, p) in enumerate(lines, 6):
        ws[f"A{i}"], ws[f"B{i}"], ws[f"C{i}"], ws[f"D{i}"], ws[f"E{i}"], ws[f"F{i}"] = code, desc, color, q, p, q * p
    ws.merge_cells("A6:A7"); ws.merge_cells("B6:B7"); ws.merge_cells("A8:A9"); ws.merge_cells("B8:B9")
    ws["D11"], ws["F11"] = 14, 9690
    ws["A13"], ws["B13"] = "إجمالي الفاتورة      ", 9690
    ws["A14"], ws["B14"], ws["C14"] = "الخصم", round(9690 * disc), disc
    ws["A15"], ws["B15"] = "اجل", 8721
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = name
    return buf


class InvoiceImportTests(TestCase):
    def setUp(self):
        self.u, self.c = login("boss", ROLE_ACCOUNTS_MANAGER)
        self.url = reverse("invoice_import")
        ClothingModel.objects.create(name="تريكو نجمه", code="F2003", unit_cost=D("300"))

    def test_paper_invoices_for_chosen_customer(self):
        from trade.models import Customer, SaleInvoice
        cust = Customer.objects.create(name="هيثم - شرم الشيخ", customer_type="credit")
        self.c.post(self.url, {"step": "upload", "files": [invoice_file()]})            # من غير عميل: مرفوض
        self.assertIsNone(self.client.session.get("invoice_import"))
        self.c.post(self.url, {"step": "upload", "customer": cust.pk,
                               "files": [invoice_file(), invoice_file(client="محل النور", number="88", disc=0, name="b.xlsx")]})
        page = self.c.get(self.url).content.decode()
        for t in ("#1267", "#88", "K15", "الاسم في الفاتورة: محل النور", "8,721.00"):
            self.assertIn(t, page)
        r = self.c.post(self.url, {"step": "confirm"})
        self.assertRedirects(r, reverse("customer_detail", args=[cust.pk]), fetch_redirect_response=False)
        self.assertEqual(Customer.objects.count(), 1)                                   # مفيش عملاء اتعملوا
        self.assertEqual(SaleInvoice.objects.filter(customer=cust).count(), 2)          # الاتنين على العميل المختار
        self.assertEqual(Customer.objects.with_balance().get(pk=cust.pk).balance, D("8721") + D("9690"))
        inv = SaleInvoice.objects.get(customer=cust, notes__contains="رقم 1267 ")
        self.assertEqual((inv.is_confirmed, inv.payment_type, inv.date.isoformat(), inv.discount),
                         (True, "credit", "2026-11-03", D("969")))
        zeti = Variant.objects.get(model__code="F2003", size=LUMP_SIZE, color="زيتي")
        self.assertEqual(zeti.quantity, -6)                                            # الفاتورتين: 3 + 3 باللون
        self.assertEqual(inv.items.get(variant=zeti).unit_cost, D("300"))              # المكسب من تكلفة الصنف
        self.assertTrue(ClothingModel.objects.filter(code="K15", category="knitwear").exists())
        # نفس الفاتورة تاني: مابتتكررش، ورقم جديد بيتسجل
        self.c.post(self.url, {"step": "upload", "customer": cust.pk, "files": [invoice_file(), invoice_file(number="1268", name="c.xlsx")]})
        self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(SaleInvoice.objects.filter(customer=cust).count(), 3)

    def test_bad_file(self):
        bad = io.BytesIO(b"not excel")
        bad.name = "x.xlsx"
        from trade.models import Customer
        cust = Customer.objects.create(name="عميل")
        self.c.post(self.url, {"step": "upload", "customer": cust.pk, "files": [bad]})
        page = self.c.get(self.url).content.decode()
        self.assertIn("مش ملف Excel", page)
        self.assertNotIn("تأكيد وتسجيل", page)


class HistoryWithPaymentsTests(TestCase):
    """علامة "سجّل الدفعات": الدفعات بتتسجل على الحساب بتاريخها ونوعها من غير ما تلمس الخزن"""

    def setUp(self):
        self.u, self.c = login("boss", ROLE_ACCOUNTS_MANAGER)

    def test_supplier_payments(self):
        url = reverse("supplier_history")
        cash_before = CashEntry.objects.count()
        self.c.post(url, {"step": "upload", "party": "المصنع", "file": sheet(ROWS), "with_payments": "1"})
        self.assertIn("الدفعات (هتتسجل)", self.c.get(url).content.decode())
        self.c.post(url, {"step": "confirm"})
        sup = Supplier.objects.get(name="المصنع")
        goods = D(41400 * 2 + 49200 + 16810)
        self.assertEqual(sup.balance, goods - D(679354 + 50000))
        self.assertEqual(SupplierPayment.objects.filter(supplier=sup).count(), 2)
        self.assertEqual(CashEntry.objects.count(), cash_before)                     # الخزن ماتلمستش
        st = supplier_statement(sup)
        self.assertTrue(any("خيط" in e["no"] for e in st["entries"]))
        self.c.post(url, {"step": "undo", "party_id": sup.pk})
        self.assertFalse(SupplierPayment.objects.filter(supplier=sup).exists())
        self.assertEqual(Supplier.objects.get(pk=sup.pk).balance, 0)

    def test_customer_payments(self):
        from trade.models import Customer, Payment
        url = reverse("customer_history")
        rows = [[datetime(2026, 10, 1), "A1008", "تريكو موهير بولو", 10, 600, 6000, None, None],
                [datetime(2026, 10, 3), None, "دفعة", None, None, None, 2500, "تحويل"]]
        self.c.post(url, {"step": "upload", "party": "تاجر", "file": sheet(rows), "with_payments": "1"})
        self.c.post(url, {"step": "confirm"})
        cust = Customer.objects.get(name="تاجر")
        self.assertEqual(Customer.objects.with_balance().get(pk=cust.pk).balance, D("3500"))
        p = Payment.objects.get(customer=cust)
        self.assertEqual((p.amount, p.method, p.box), (D("2500"), "transfer", None))
        self.assertEqual(CashEntry.objects.count(), 0)
        self.c.post(url, {"step": "undo", "party_id": cust.pk})
        self.assertFalse(Payment.objects.filter(customer=cust).exists())
        self.assertEqual(Customer.objects.with_balance().get(pk=cust.pk).balance, 0)


class InvoiceShapesTests(TestCase):
    """أشكال تانية للفاتورة كانت بتوقّع الصفحة (500): عناوين مختلفة، عربي، تاريخ Excel في خلية لوحده"""

    def make(self, headers, date_label="Date :  3-11-2026", date_val=None, disc=("الخصم", 150, 0.1)):
        wb = Workbook()
        ws = wb.active
        ws["D2"], ws["D3"], ws["D4"] = "Client : x", "Invoice No. : 5", date_label
        if date_val:
            ws["E4"] = date_val
        for c, v in zip("ABCDEF", headers):
            ws[f"{c}5"] = v
        ws["A6"], ws["B6"], ws["C6"], ws["D6"], ws["E6"] = "F1", "تريكو", "اسود", 3, 500
        ws["A8"], ws["B8"], ws["C8"] = disc
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        buf.name = "t.xlsx"
        return buf

    def test_shapes(self):
        from trade.history_import import parse_invoices
        shapes = [
            self.make(["CODE", "Description", "Color", "Quantity", "Unit Price", "Total"]),
            self.make(["كود الصنف", "الصنف", "اللون", "الكمية", "السعر", "الاجمالي"], "التاريخ", datetime(2026, 11, 3)),
            self.make(["CODE", "Discription", "color", "Qty", "Price", "Total"], "Date :", datetime(2026, 11, 3)),
            self.make(["CODE", "Discription", "color", "Qty", "Price", "Total"], disc=("Discount", 150, 0.1)),
        ]
        for f in shapes:
            d = parse_invoices([f])
            self.assertEqual(d["errors"], [])
            inv = d["invoices"][0]
            self.assertEqual((inv["date"], inv["net"], inv["number"]), ("2026-11-03", "1350.00", "5"))
        d = parse_invoices([self.make(["CODE", "Discription", "color", "Qty", "x", "Total"])])
        self.assertIn("السعر/Price", d["errors"][0])                                # رسالة مش 500
