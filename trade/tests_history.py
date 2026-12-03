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
        r = self.c.post(self.url, {"step": "upload", "supplier": "مصنع النور", "file": sheet(ROWS)})
        self.assertEqual(r.status_code, 302)
        page = self.c.get(self.url).content.decode()
        for t in ("هيتكوّد مورد جديد", "A1008", "345", "مش هتتسجل من هنا"):    # 92+92+120+41 = 345 قطعة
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
        self.assertEqual(supplier_statement(sup)["totals"]["balance"], goods)
        # مايتسجلش مرتين
        self.c.post(self.url, {"step": "upload", "supplier": "مصنع  النور", "file": sheet(ROWS)})
        self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(PurchaseInvoice.objects.filter(supplier=sup).count(), 2)
        # امسح وارفع تاني: الكمية بتطلع من المخزن
        self.assertIn("امسح وارفع تاني", self.c.get(self.url).content.decode())
        self.c.post(self.url, {"step": "undo", "supplier_id": sup.pk})
        self.assertFalse(PurchaseInvoice.objects.filter(supplier=sup).exists())
        self.assertEqual(Variant.objects.get(pk=a.pk).quantity, 0)
        self.c.post(self.url, {"step": "upload", "supplier": "مصنع النور", "file": sheet(ROWS)})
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
        self.c.post(self.url, {"step": "undo", "supplier_id": sup.pk})
        self.assertFalse(PurchaseInvoice.objects.filter(supplier=sup).exists())
        self.assertFalse(SupplierPayment.objects.filter(supplier=sup).exists())
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 0)
        self.assertEqual(sup.balance, 0)

    def test_errors_and_permission(self):
        bad = ROWS + [[datetime(2026, 11, 27), "F2004", "تريكو LV", 10, 410, 9999, None, None]]
        self.c.post(self.url, {"step": "upload", "supplier": "مصنع", "file": sheet(bad)})
        page = self.c.get(self.url).content.decode()
        self.assertIn("مش بيساوي الإجمالي", page)
        self.assertNotIn("تأكيد وتسجيل", page)
        _w, wm = login("wm", ROLE_WAREHOUSE_MANAGER)
        self.assertEqual(wm.get(self.url).status_code, 403)
