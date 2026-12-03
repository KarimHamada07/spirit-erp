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

    def test_import_full_history(self):
        cash_before = CashEntry.objects.count()
        r = self.c.post(self.url, {"step": "upload", "supplier": "مصنع النور", "file": sheet(ROWS)})
        self.assertEqual(r.status_code, 302)
        page = self.c.get(self.url).content.decode()
        for t in ("هيتكوّد مورد جديد", "A1008", "345"):              # 92+92+120+41 = 345 قطعة
            self.assertIn(t, page)
        r = self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(r.status_code, 302)
        sup = Supplier.objects.get(name="مصنع النور")
        goods = D(41400 * 2 + 49200 + 16810)
        self.assertEqual(sup.balance, goods - D(679354 + 50000))
        self.assertEqual(PurchaseInvoice.objects.filter(supplier=sup, is_confirmed=True).count(), 2)   # يومين
        self.assertEqual(SupplierPayment.objects.filter(supplier=sup).count(), 2)
        self.assertEqual(CashEntry.objects.count(), cash_before)                      # الخزن ماتلمستش
        self.assertFalse(CashBox.objects.get(name="دفعات قبل السيستم").is_active)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 0)              # المخزن ماتلمسش
        self.assertTrue(all(v.quantity == 0 for v in Variant.objects.all()))
        self.assertTrue(ClothingModel.objects.filter(code="A1008", category="knitwear").exists())
        self.assertTrue(Variant.objects.filter(model__code="F2004", size=LUMP_SIZE).exists())
        st = supplier_statement(sup)
        self.assertEqual(st["totals"]["balance"], sup.balance)
        self.assertTrue(any("خيط" in e["ref"] for e in st["entries"]))
        # مايتسجلش مرتين
        self.c.post(self.url, {"step": "upload", "supplier": "مصنع  النور", "file": sheet(ROWS)})
        self.c.post(self.url, {"step": "confirm"})
        self.assertEqual(PurchaseInvoice.objects.filter(supplier=sup).count(), 2)

    def test_errors_and_permission(self):
        bad = ROWS + [[datetime(2026, 11, 27), "F2004", "تريكو LV", 10, 410, 9999, None, None]]
        self.c.post(self.url, {"step": "upload", "supplier": "مصنع", "file": sheet(bad)})
        page = self.c.get(self.url).content.decode()
        self.assertIn("مش بيساوي الإجمالي", page)
        self.assertNotIn("تأكيد وتسجيل", page)
        _w, wm = login("wm", ROLE_WAREHOUSE_MANAGER)
        self.assertEqual(wm.get(self.url).status_code, 403)
