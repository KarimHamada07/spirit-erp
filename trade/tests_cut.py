"""بيان القص: نفس أرقام شيت الإكسل، والاستلام بالسيري بيدخل المخزن بالمقاس بالتكلفة"""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from trade.models import ClothingModel, CutSheet, StockLevel, Variant, Warehouse
from trade.roles import ROLE_ACCOUNTS_MANAGER, ROLE_SALES, ROLE_WAREHOUSE_MANAGER
from trade.tests_hr import login


class CutSheetTests(TestCase):
    def setUp(self):
        self.m = ClothingModel.objects.create(name="بليزر", code="BL01", series_sizes="S, M, L, XL", series_size=4)
        for s in ("S", "M", "L", "XL"):
            Variant.objects.create(model=self.m, size=s, color="بني", sale_price=D("1500"))
        # أول سطر في الشيت: BL01 بنى C1 بوكليت كاروه
        self.sheet = CutSheet.objects.create(
            model=self.m, color="بني", fabric="بنى C1 بوكليت كاروه", price=D("265"), received_qty=D("50"),
            pieces=28, spread_weight=D("7.1"), actual_used=D("50"), labor=D("220"), accessories=D("25"),
            lining=D("60"), expenses=D("5"), transport=D("3"))

    def test_formulas_match_excel(self):
        s = self.sheet
        self.assertEqual(s.total_price, D("13250"))                       # G = F × E
        self.assertEqual(s.piece_use, D("1.775"))                         # J = I ÷ 4
        self.assertEqual(s.waste, D("1"))                                 # K = F × 2%
        self.assertEqual(s.net_received, D("49"))                         # L
        self.assertEqual(s.expected_use, D("49.7"))                       # M = H × J
        self.assertEqual(s.expected_balance, D("-0.7"))                   # N (بالسالب زي الشيت)
        self.assertEqual(s.piece_fabric_cost, D("470.375"))               # O = J × E
        self.assertAlmostEqual(float(s.actual_piece_use), 50 / 28, 6)     # Q = P ÷ H
        self.assertAlmostEqual(float(s.actual_piece_fabric_cost), 50 / 28 * 265, 4)   # R
        self.assertEqual(s.actual_balance, D("0"))                        # S = F − P
        self.assertAlmostEqual(float(s.unit_cost), 313 + 50 / 28 * 265, 4)            # AA = SUM(T:Z) + R
        self.assertTrue(s.over_use)                                       # الفعلي 1.786 > المتوقع 1.775
        s.actual_used = None                                              # لسه ما اتكتبش الفعلي: بالمتوقع
        self.assertEqual(s.unit_cost, D("313") + D("470.375"))
        s.pieces_per_spread, s.waste_pct = 5, D("3")                      # بيتغيروا من صنف للتاني
        self.assertEqual((s.piece_use, s.waste), (D("1.42"), D("1.5")))

    def test_receive_by_series_into_stock(self):
        shop = Warehouse.shop()
        r = self.sheet.receive(4, warehouse=shop)                         # 4 سيري × 4 مقاسات
        self.assertEqual((r.pieces, r.sizes), (16, {"S": 4, "M": 4, "L": 4, "XL": 4}))
        cost = self.sheet.unit_cost.quantize(D("0.01"))
        for v in Variant.objects.filter(model=self.m):
            self.assertEqual((v.quantity, v.avg_cost.quantize(D("0.01"))), (4, cost))
            self.assertEqual(StockLevel.objects.get(warehouse=shop, variant=v).quantity, 4)
        self.m.refresh_from_db()
        self.assertEqual(self.m.unit_cost, cost)                          # تكلفة الصنف اتحدثت
        self.assertEqual(self.sheet.remaining, 12)
        with self.assertRaises(ValidationError):
            self.sheet.receive(4)                                         # 16 > المتبقي 12
        self.sheet.receive(3)
        self.assertEqual(self.sheet.remaining, 0)

    def test_repeated_size_in_series(self):
        self.m.series_sizes = "M, L, L, XL"
        self.m.save()
        r = self.sheet.receive(2)
        self.assertEqual(r.sizes, {"M": 2, "L": 4, "XL": 2})

    def test_color_must_be_coded(self):
        bad = CutSheet(model=self.m, color="أخضر", pieces=10)
        with self.assertRaises(ValidationError):
            bad.full_clean()

    def test_page_receive_and_permissions(self):
        _u, boss = login("boss", ROLE_ACCOUNTS_MANAGER)
        _w, wh = login("wh", ROLE_WAREHOUSE_MANAGER)
        _s, sales = login("sales", ROLE_SALES)
        url = reverse("cut_sheets")
        self.assertEqual(sales.get(url).status_code, 403)
        page = boss.get(url).content.decode()
        for t in ("BL01", "بنى C1 بوكليت كاروه", "-0.70", "استلام"):
            self.assertIn(t, page)
        self.assertEqual(wh.get(url).status_code, 403)                    # الإنتاج بقى لمدير الحسابات بس
        r = boss.post(reverse("cut_receive", args=[self.sheet.pk]), {"series": 2, "warehouse": Warehouse.main().pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.sheet.receipts.get().pieces, 8)
        self.assertEqual(sales.post(reverse("cut_receive", args=[self.sheet.pk]), {"series": 1}).status_code, 403)
        x = boss.get(url, {"format": "xlsx"})
        self.assertEqual(x["Content-Type"].split(";")[0],
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        add = boss.get(reverse("admin:trade_cutsheet_add"))
        self.assertContains(add, "عدد قطع الفرشة")
