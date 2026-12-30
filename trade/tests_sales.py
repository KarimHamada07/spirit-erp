"""المبيعات الجديدة: نوع الفاتورة والتسليم وطرق السداد (ومنها من الحساب)، حد الائتمان وتغيير التاريخ بموافقة
مدير الحسابات، المرتجع بالعميل والصنف (FIFO على الفواتير)، وكشف الحساب بالإجماليات."""
import io
import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from trade.models import (CashBox, ClothingModel, Customer, SaleInvoice, SaleReturn, Seller, Variant)
from trade.roles import ROLE_ACCOUNTS_MANAGER, ROLE_SALES
from trade.statements import customer_statement
from trade.tests_hr import login

D = Decimal


class SalesBase(TestCase):
    def setUp(self):
        self.seller = Seller.objects.get(name="خالد فلكس")
        self.box = CashBox.objects.get(name="كاش المحل")
        self.sales_u, self.sales = login("sales", ROLE_SALES)
        self.boss_u, self.boss = login("boss", ROLE_ACCOUNTS_MANAGER)
        m = ClothingModel.objects.create(name="هودي", code="H-1", category="sweatshirt", series_size=3,
                                         series_sizes="L, L, L")
        self.v = Variant.objects.create(model=m, size="L", color="أسود", sale_price=D("500"), wholesale_price=D("400"))
        Variant.objects.filter(pk=self.v.pk).update(quantity=50, avg_cost=D("200"))
        self.cust = Customer.objects.create(name="تاجر", phone="01011111111", customer_type="installments",
                                            credit_limit=D("1000"), seller=self.seller)

    def sell(self, client, qty, payments, channel="retail", price=None, **extra):
        body = {"items": [{"id": self.v.pk, "qty": qty, "price": price or (400 if channel == "wholesale" else 500)}],
                "customer": self.cust.pk, "seller": self.seller.pk, "channel": channel, "delivery": "shipping",
                "notes": "تتسلم الخميس", "payments": payments, **extra}
        return client.post(reverse("pos_checkout"), json.dumps(body), content_type="application/json")

    def balance(self):
        return Customer.objects.with_balance().get(pk=self.cust.pk).balance


class InvoiceTests(SalesBase):
    def test_mixed_payment_and_print_layout(self):
        r = self.sell(self.sales, 2, [{"box": self.box.pk, "amount": 300}, {"box": "account", "amount": 700}])
        self.assertTrue(r.json()["ok"], r.content)
        inv = SaleInvoice.objects.get()
        self.assertEqual((inv.payment_type, inv.account_amount, inv.delivery), ("credit", D("700"), "shipping"))
        self.assertEqual(self.balance(), D("700"))
        page = self.sales.get(reverse("sale_print", args=[inv.pk])).content.decode()
        for text in ("فاتورة قطاعي", "من الحساب", "شركة الشحن", "تتسلم الخميس", "إجمالي القطع", "صافي الفاتورة", "هودي"):
            self.assertIn(text, page)

    def test_payments_must_match_and_cash_customer_cannot_use_account(self):
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 100}])
        self.assertIn("لازم يساوي صافي الفاتورة", r.json()["error"])
        self.cust.customer_type = "cash"
        self.cust.save()
        r = self.sell(self.sales, 1, [{"box": "account", "amount": 500}])
        self.assertIn("عميل نقدي", r.json()["error"])

    def test_credit_limit_needs_approval(self):
        r = self.sell(self.sales, 3, [{"box": "account", "amount": 1500}])          # الحد 1000
        d = r.json()
        self.assertTrue(d["pending"])
        inv = SaleInvoice.objects.get()
        self.assertEqual((inv.is_confirmed, inv.approval), (False, "pending"))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 50)       # لسه ما اتخصمش
        self.assertEqual(self.sales.get(reverse("sale_approvals")).status_code, 403)
        self.assertContains(self.boss.get(reverse("dashboard")), "فواتير بيع مستنية موافقتك")
        self.assertContains(self.boss.get(reverse("sale_approvals")), "حد الائتمان")
        self.boss.post(reverse("sale_approvals"), {"invoice": inv.pk, "decision": "approve"})
        inv.refresh_from_db()
        self.assertEqual((inv.is_confirmed, inv.approval, inv.approved_by), (True, "approved", self.boss_u))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 47)
        self.assertEqual(self.balance(), D("1500"))
        # مدير الحسابات نفسه: من غير انتظار
        r = self.sell(self.boss, 1, [{"box": "account", "amount": 500}])
        self.assertFalse(r.json()["pending"])

    def test_date_change_needs_approval_and_reject(self):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 500}], date=yesterday)
        self.assertTrue(r.json()["pending"])
        inv = SaleInvoice.objects.get()
        self.assertIn("مش النهارده", inv.approval_reason)
        self.boss.post(reverse("sale_approvals"), {"invoice": inv.pk, "decision": "reject"})
        inv.refresh_from_db()
        self.assertEqual((inv.approval, inv.is_confirmed), ("rejected", False))
        self.assertEqual(self.box.balance, D("0"))
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(self.sell(self.boss, 1, [{"box": self.box.pk, "amount": 500}], date=tomorrow).status_code, 400)

    def test_channels_and_prices(self):
        self.assertTrue(self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 400}], channel="wholesale").json()["ok"])
        # نفس العميل: آخر سعر ليه (400) بيمشي على أي نوع فاتورة
        self.assertTrue(self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 400}], channel="marketing", price=400).json()["ok"])
        self.assertEqual(sorted(SaleInvoice.objects.values_list("channel", flat=True)), ["marketing", "wholesale"])
        page = self.sales.get(reverse("pos")).content.decode()
        self.assertIn("تسويق", page)
        self.assertIn('"series": ["L", "L", "L"]', page)


class CustomerReturnFifoTests(SalesBase):
    def test_return_by_customer_spans_invoices_fifo(self):
        # فاتورتين آجل لنفس الصنف بسعرين: 450 (القديمة) و 500
        self.sell(self.boss, 2, [{"box": "account", "amount": 900}], price=450)
        self.sell(self.boss, 2, [{"box": "account", "amount": 1000}])
        first, second = SaleInvoice.objects.order_by("id")
        self.assertEqual(self.balance(), D("1900"))
        d = self.sales.get(reverse("pos_return_customer"), {"customer": self.cust.pk}).json()
        item = d["items"][0]
        self.assertEqual((item["returnable"], item["lots"][0]["price"]), (4, 450.0))
        # 3 قطع: 2 من الأولى (450) + 1 من التانية (500) = 1400؛ 1000 من الحساب و 400 كاش
        body = {"customer": self.cust.pk, "variants": [{"variant": self.v.pk, "qty": 3}], "reason": "عيب",
                "delivery": "shipping", "notes": "رجعت مع المندوب",
                "refunds": [{"box": "account", "amount": 1000}, {"box": self.box.pk, "amount": 400}]}
        r = self.sales.post(reverse("pos_return"), json.dumps(body), content_type="application/json")
        self.assertTrue(r.json()["ok"], r.content)
        rets = list(SaleReturn.objects.order_by("id"))
        self.assertEqual([r_.invoice_id for r_ in rets], [first.pk, second.pk])
        self.assertEqual(len({r_.group for r_ in rets}), 1)
        self.assertEqual(sum((r_.total for r_ in rets), D("0")), D("1400"))
        self.assertEqual(self.balance(), D("900"))                       # 1900 − 1000
        self.assertEqual(self.box.balance, D("-400"))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 50 - 4 + 3)
        page = self.sales.get(r.json()["print_url"]).content.decode()
        for text in ("عيب", "رجعت مع المندوب", "شركة الشحن", "1,400.00"):
            self.assertIn(text, page)
        # مفيش سبب = مرفوض، وأكتر من المتاح = مرفوض
        body.update(reason="")
        self.assertIn("سبب", self.sales.post(reverse("pos_return"), json.dumps(body), content_type="application/json").json()["error"])
        body.update(reason="x", variants=[{"variant": self.v.pk, "qty": 5}])
        self.assertEqual(self.sales.post(reverse("pos_return"), json.dumps(body), content_type="application/json").status_code, 400)

    def test_return_discount_and_statement_totals(self):
        self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 400}, {"box": "account", "amount": 600}])
        body = {"customer": self.cust.pk, "variants": [{"variant": self.v.pk, "qty": 1}], "reason": "مقاس",
                "discount": 50, "refunds": [{"box": "account", "amount": 450}]}
        self.assertTrue(self.sales.post(reverse("pos_return"), json.dumps(body), content_type="application/json").json()["ok"])
        self.assertEqual(self.balance(), D("150"))                  # 600 − 450
        st = customer_statement(Customer.objects.get(pk=self.cust.pk))
        summary = dict(st["summary"])
        self.assertEqual((summary["إجمالي الفواتير"], summary["إجمالي المرتجعات"], summary["إجمالي الدفعات"]),
                         (D("1000"), D("450"), D("400")))
        self.assertEqual(st["totals"]["balance"], D("150"))


class WholesaleSeriesTests(SalesBase):
    def test_wholesale_invoice_shows_series(self):
        m = ClothingModel.objects.create(name="تيشرت", code="T-7", category="tshirt", series_sizes="M, L, L, XL", series_size=4)
        vs = {}
        for sz in ("M", "L", "XL"):
            v = Variant.objects.create(model=m, size=sz, color="أبيض", sale_price=D("200"), wholesale_price=D("120"))
            Variant.objects.filter(pk=v.pk).update(quantity=30)
            vs[sz] = v
        # 2 سيري (M×2, L×4, XL×2) + قطعة M زيادة
        items = [{"id": vs["M"].pk, "qty": 3, "price": 120}, {"id": vs["L"].pk, "qty": 4, "price": 120},
                 {"id": vs["XL"].pk, "qty": 2, "price": 120}]
        body = {"items": items, "customer": None, "seller": self.seller.pk, "channel": "wholesale",
                "payments": [{"box": self.box.pk, "amount": 1080}]}
        r = self.boss.post(reverse("pos_checkout"), json.dumps(body), content_type="application/json")
        self.assertTrue(r.json()["ok"], r.content)
        page = self.boss.get(r.json()["print_url"]).content.decode()
        self.assertIn("<b>2</b> سيري (4 قطع)", page)
        self.assertIn("<b>1</b> قطعة", page)
        for gone in ("مقاسات السيري", "إجمالي السيريهات", "سعر السيري", "L×2"):
            self.assertNotIn(gone, page)
        pdf = self.boss.get(reverse("sale_pdf", args=[r.json()["id"]]))
        self.assertEqual(pdf.status_code, 200)


class OnlineSlipsTests(SalesBase):
    def test_three_slips_per_a4_page(self):
        from trade.models import OnlineOrder
        orders = [OnlineOrder.create_order(customer_name=f"عميل {n}", phone=f"0100000000{n}", address="القاهرة - مدينة نصر",
                                           notes="", discount=D("0"), shipping_fee=D("60"), shipping_cost=D("45"),
                                           items=[{"id": self.v.pk, "qty": 1, "price": 500}], seller=self.seller)
                  for n in range(4)]
        orders[3].set_status(OnlineOrder.SHIPPED)
        page = self.sales.get(reverse("online_print")).content.decode()      # المتجهز بس
        self.assertEqual((page.count('class="page"'), page.count('class="slip"')), (1, 3))
        self.assertIn("560.00", page)
        self.assertNotIn("عميل 3", page)
        page = self.sales.get(reverse("online_print"), {"ids": ",".join(str(o.pk) for o in orders)}).content.decode()
        self.assertEqual((page.count('class="page"'), page.count('class="slip"')), (2, 4))
        self.assertContains(self.sales.get(reverse("online_list")), "اطبع بوالص المتجهز (3)")


class BarcodeTests(SalesBase):
    def test_variant_barcode_labels_and_scan(self):
        from trade.barcodes import barcode_error, online_code, sale_code
        self.assertEqual(self.v.barcode, f"20{self.v.pk:06d}")
        # باركود المصنع
        item = reverse("code_item_edit", args=[self.v.model_id])
        self.boss.post(item, {"what": "barcodes", f"barcode_{self.v.pk}": "6221234567890"})
        self.v.refresh_from_db()
        self.assertEqual(self.v.barcode, "6221234567890")
        self.assertIn("31", barcode_error("31000005"))                   # شبه باركود الفواتير
        self.assertIn("محجوز", barcode_error("20999999", self.v.pk))
        self.assertIn('"barcode": "6221234567890"', self.sales.get(reverse("pos")).content.decode())
        # الملصقات
        page = self.boss.get(reverse("barcode_labels"), {"models": self.v.model_id})
        self.assertContains(page, "6221234567890")
        pdf = self.boss.post(reverse("barcode_labels"), {"v": self.v.pk, f"n_{self.v.pk}": 3, "size": "50x30", "price": 1})
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        # باركود الفاتورة بيفتحها
        r = self.sell(self.boss, 1, [{"box": self.box.pk, "amount": 500}])
        inv = r.json()["id"]
        page = self.boss.get(reverse("sale_print", args=[inv])).content.decode()
        self.assertIn("<svg", page)
        self.assertRedirects(self.boss.get(reverse("scan_open"), {"c": sale_code(inv)}),
                             reverse("sale_print", args=[inv]), fetch_redirect_response=False)
        self.assertRedirects(self.boss.get(reverse("scan_open"), {"c": "٦٢٢١٢٣٤٥٦٧٨٩٠"}),
                             item, fetch_redirect_response=False)
        lookup = self.sales.get(reverse("pos_return_lookup"), {"invoice": sale_code(inv)}).json()
        self.assertEqual(lookup["invoice"]["id"], inv)
        from trade.models import OnlineOrder
        o = OnlineOrder.create_order(customer_name="ع", phone="01000000000", address="", notes="", discount=D("0"),
                                     shipping_fee=D("0"), shipping_cost=D("0"),
                                     items=[{"id": self.v.pk, "qty": 1, "price": 500}], seller=self.seller)
        self.assertRedirects(self.boss.get(reverse("scan_open"), {"c": online_code(o.pk)}),
                             reverse("online_detail", args=[o.pk]), fetch_redirect_response=False)
        self.assertIn("<svg", self.boss.get(reverse("online_print")).content.decode())


class CostAndHoldTests(SalesBase):
    def test_item_cost_margins_and_customer_profit(self):
        m = self.v.model
        Variant.objects.filter(pk=self.v.pk).update(avg_cost=0)
        self.boss.post(reverse("code_item_edit", args=[m.pk]),
                       {"code": m.code, "name": m.name, "category": "sweatshirt", "sizes": "L", "colors": "أسود",
                        "series": "L, L, L", "unit_cost": "250"})
        m.refresh_from_db()
        self.assertEqual(m.unit_cost, D("250"))
        page = self.boss.get(reverse("code_item_edit", args=[m.pk])).content.decode()
        self.assertIn("مكسب القطاعي", page)
        self.assertIn("250.00", page)                        # 500 − 250 قطاعي
        self.assertIn("150.00", page)                        # 400 − 250 جملة
        # التكلفة وقت البيع بتتاخد من التكويد لما مفيش متوسط تكلفة
        self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 900}], channel="wholesale", price=450)
        inv = SaleInvoice.objects.get()
        self.assertEqual(inv.items.get().unit_cost, D("250"))
        page = self.boss.get(reverse("customer_profit")).content.decode()
        self.assertIn(self.cust.name, page)
        self.assertIn("400.00", page)                        # الربح (450−250)×2
        self.assertIn("44.4%", page)                         # أقصى خصم 400 ÷ 900
        self.assertEqual(self.sales.get(reverse("customer_profit")).status_code, 403)

    def test_online_hold_shows_in_inventory_and_pos(self):
        from trade.models import OnlineOrder
        o = OnlineOrder.create_order(customer_name="ع", phone="01000000000", address="", notes="", discount=D("0"),
                                     shipping_fee=D("0"), shipping_cost=D("0"),
                                     items=[{"id": self.v.pk, "qty": 3, "price": 500}], seller=self.seller)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 47)       # مش متاح للبيع
        page = self.boss.get(reverse("inventory_detail", args=[self.v.model_id])).content.decode()
        self.assertIn("هولد في الشحن", page)
        self.assertIn("3 متجهز", page)
        self.assertIn('"held": 3', self.sales.get(reverse("pos")).content.decode())
        o.set_status(OnlineOrder.SHIPPED)
        self.assertIn("3 اتشحن", self.boss.get(reverse("inventory_detail", args=[self.v.model_id])).content.decode())
        o.set_status(OnlineOrder.RETURNED)                                    # رجع: للمتاح
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 50)
        self.assertIn('"held": 0', self.sales.get(reverse("pos")).content.decode())


class SaleAdminFormTests(SalesBase):
    def post(self, client, qty=2, price="500", channel="retail", seller=None, discount="", method="cash", box=None):
        url = reverse("admin:trade_saleinvoice_add")
        data = {"customer": self.cust.pk, "date": timezone.localdate().isoformat(),
                "pay_method": method, "pay_box": box if box is not None else self.box.pk,
                "channel": channel, "seller": seller or "", "discount": discount, "discount_percent": "",
                "notes": "", "delivery": "customer",
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
                "items-0-model_code": self.v.model.code, "items-0-color": "أسود", "items-0-size": "L",
                "items-0-quantity": str(qty), "items-0-unit_price": price}
        return client.post(url, data)

    def test_rules(self):
        other = Seller.objects.create(name="بائع تاني")
        # السعر أقل من سعر البيع = مرفوض، والكمية أكتر من الرصيد = مرفوض
        self.assertContains(self.post(self.boss, price="450"), "ينفع تزوّد بس")
        self.assertContains(self.post(self.boss, qty=51), "50 بس")
        # الجملة: أقل سعر = سعر الجملة
        self.assertEqual(self.post(self.boss, price="400", channel="wholesale").status_code, 302)
        # البائع بيتاخد من العميل حتى لو اتبعت غيره (غير مدير الحسابات)، والخصم الفاضي = صفر، والسعر الفاضي = سعر البيع
        self.assertEqual(self.post(self.sales, price="", seller=other.pk).status_code, 302)
        inv = SaleInvoice.objects.order_by("-id").first()
        self.assertEqual((inv.seller, inv.discount, inv.items.get().unit_price), (self.seller, D("0"), D("500")))
        self.assertEqual(self.post(self.boss, price="", seller=other.pk).status_code, 302)
        inv = SaleInvoice.objects.order_by("-id").first()
        self.assertEqual(inv.seller, other)                                      # مدير الحسابات يقدر يغيّره
        # الربحية لمدير الحسابات بس
        page = self.boss.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode()
        self.assertIn("ربحية الفاتورة", page)
        self.assertNotIn("ربحية الفاتورة", self.sales.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode())
        self.assertNotIn("field-profit_col", self.sales.get(reverse("admin:trade_saleinvoice_changelist")).content.decode())
        self.assertIn("field-profit_col", self.boss.get(reverse("admin:trade_saleinvoice_changelist")).content.decode())


    def test_pay_method_custody_and_treasury(self):
        from trade.models import CashBox
        from trade.sale_admin import confirm_sales  # noqa: F401
        wallet = CashBox.objects.get(method="wallet", holder="هشام")       # اتعملت لوحدها
        self.assertTrue(CashBox.objects.filter(method="bank", holder="محمد طارق").exists())
        # العهدة لازم تبقى من نفس النوع
        self.assertContains(self.post(self.boss, method="wallet", box=self.box.pk), "مش محفظة")
        self.assertContains(self.post(self.boss, method="instapay", box=""), "اختار العهدة")
        self.assertEqual(self.post(self.boss, method="wallet", box=wallet.pk).status_code, 302)
        inv = SaleInvoice.objects.order_by("-id").first()
        self.assertEqual((inv.payment_type, inv.payment_plan[0]["box"]), ("cash", wallet.pk))
        changelist = reverse("admin:trade_saleinvoice_changelist")
        self.boss.post(changelist, {"action": "confirm_sales", "_selected_action": [inv.pk]})
        inv.refresh_from_db()
        self.assertTrue(inv.is_confirmed)
        self.assertEqual(wallet.balance, D("1000"))                               # السداد سمّع في الخزنة
        html = self.boss.get(reverse("sale_print", args=[inv.pk])).content.decode()
        self.assertIn("<span>محفظة</span>", html)
        self.assertNotIn("هشام", html)                                             # العهدة مش في الفاتورة
        # التسوية: من رصيد العميل (بتتسجل على حسابه)، من غير خزنة. لازم يبقى ليه رصيد يغطي الفاتورة
        self.assertContains(self.post(self.boss, qty=1, method="settle", box=""), "رصيده عندنا 0.00 بس")
        from trade.models import Payment
        Payment.objects.create(customer=self.cust, amount=D("500"), box=self.box)      # دفع مقدم 500
        self.assertEqual(self.post(self.boss, qty=1, method="settle", box="").status_code, 302)
        inv2 = SaleInvoice.objects.order_by("-id").first()
        self.boss.post(changelist, {"action": "confirm_sales", "_selected_action": [inv2.pk]})
        inv2.refresh_from_db()
        self.assertEqual((inv2.is_confirmed, inv2.payment_type, inv2.account_amount), (True, "credit", D("500")))
        self.assertEqual(self.balance(), D("0"))                                    # الرصيد اتخصم منه
        self.assertIn("تسوية من رصيد العميل", self.boss.get(reverse("sale_print", args=[inv2.pk])).content.decode())


class InvoiceExtrasTests(SaleAdminFormTests):
    def test_print_button_installments_credit_and_dispatch(self):
        from trade.models import Payment
        # آجل: على حساب العميل من غير عهدة
        self.assertEqual(self.post(self.boss, qty=2, method="credit", box="").status_code, 302)
        inv = SaleInvoice.objects.order_by("-id").first()
        self.assertEqual((inv.payment_type, inv.payment_plan[0]["name"]), ("credit", "آجل"))
        page = self.boss.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode()
        self.assertIn(reverse("sale_print", args=[inv.pk]), page)               # زرار الطباعة
        self.boss.post(reverse("admin:trade_saleinvoice_changelist"), {"action": "confirm_sales", "_selected_action": [inv.pk]})
        Payment.objects.create(customer=self.cust, invoice=inv, amount=D("300"), box=self.box)
        html = self.boss.get(reverse("sale_print", args=[inv.pk])).content.decode()
        for text in ("الدفعات", "300.00", "المتبقي", "700.00", "<span>آجل</span>"):
            self.assertIn(text, html)

    def test_return_discount_warning(self):
        self.assertEqual(self.post(self.boss, qty=2, discount="100").status_code, 302)
        inv = SaleInvoice.objects.order_by("-id").first()
        self.boss.post(reverse("admin:trade_saleinvoice_changelist"), {"action": "confirm_sales", "_selected_action": [inv.pk]})
        page = self.boss.get(reverse("admin:trade_salereturn_add")).content.decode()
        raw = page.split('id="discount-notes" type="application/json">')[1].split("</script>")[0]
        self.assertIn("عليها خصم 100.00", json.loads(raw)[str(inv.pk)])


class ReturnAdminTests(SalesBase):
    def setUp(self):
        super().setUp()
        from trade.models import Supplier
        self.sup = Supplier.objects.create(name="مورد", phone="01000000009")

    def formset(self, prefix="items", **row):
        data = {f"{prefix}-TOTAL_FORMS": "1", f"{prefix}-INITIAL_FORMS": "0", f"{prefix}-MIN_NUM_FORMS": "0",
                f"{prefix}-MAX_NUM_FORMS": "1000"}
        data.update({f"{prefix}-0-{k}": v for k, v in row.items()})
        return data

    def test_purchase_return_rows_and_print(self):
        from trade.models import PurchaseReturn
        url = reverse("admin:trade_purchasereturn_add")
        base = {"supplier": self.sup.pk, "date": timezone.localdate().isoformat(), "reason": "عيب"}
        r = self.boss.post(url, {**base, **self.formset(model_code="H-1", color="أسود", size="L", quantity="60")})
        self.assertContains(r, "الرصيد 50 بس")
        r = self.boss.post(url, {**base, **self.formset(model_code="H-1", color="أسود", size="L", quantity="2", unit_cost="")})
        self.assertEqual(r.status_code, 302, r.content[:400])
        ret = PurchaseReturn.objects.get()
        self.assertEqual(ret.items.get().unit_cost, D("200"))          # افتراضي = متوسط التكلفة
        page = self.boss.get(reverse("admin:trade_purchasereturn_change", args=[ret.pk])).content.decode()
        self.assertIn(reverse("purchase_return_print", args=[ret.pk]), page)
        pr = self.boss.get(reverse("purchase_return_print", args=[ret.pk]))
        for text in ("مرتجع مورد", "H-1", "هودي", "400.00"):
            self.assertContains(pr, text)

    def test_sale_return_by_code_with_invoice_price(self):
        from trade.models import SaleReturn
        self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 800}], price=450, discount=100)
        inv = SaleInvoice.objects.get()
        url = reverse("admin:trade_salereturn_add")
        base = {"customer": self.cust.pk, "invoice": inv.pk, "date": timezone.localdate().isoformat(),
                "reason": "مقاس", "refund_mode": "box", "refund_box": self.box.pk, "delivery": "customer",
                "notes": "", "discount": "0"}
        page = self.boss.get(url).content.decode()
        self.assertIn("اسم العميل", page)
        r = self.boss.post(url, {**base, **self.formset(model_code="H-1", color="أسود", size="L", quantity="3")})
        self.assertContains(r, "ينفع يرجع من الصنف ده 2 بس")
        r = self.boss.post(url, {**base, **self.formset(model_code="H-1", color="أسود", size="L", quantity="1")})
        self.assertEqual(r.status_code, 302, r.content[:400])
        ret = SaleReturn.objects.get()
        self.assertEqual(ret.items.get().sale_item.invoice_id, inv.pk)
        self.assertEqual(ret.total, D("400"))                       # 450 بعد نصيبه من الخصم = 400
        page = self.boss.get(reverse("admin:trade_salereturn_change", args=[ret.pk])).content.decode()
        self.assertIn(reverse("return_print", args=[str(ret.pk)]), page)


class StatementLayoutTests(SalesBase):
    def test_columns_totals_and_customer_boxes(self):
        from trade.statements import customer_statement, statement_table
        self.sell(self.boss, 2, [{"box": "account", "amount": 1000}])
        body = {"customer": self.cust.pk, "variants": [{"variant": self.v.pk, "qty": 1}], "reason": "مقاس",
                "refunds": [{"box": "account", "amount": 500}]}
        self.sales.post(reverse("pos_return"), json.dumps(body), content_type="application/json")
        from trade.models import Payment
        Payment.objects.create(customer=self.cust, amount=D("200"), box=self.box)
        rows, t = statement_table(customer_statement(Customer.objects.get(pk=self.cust.pk)))
        self.assertEqual((t["invoices"], t["returns"], t["payments"], t["due"]), (D("1000"), D("500"), D("200"), D("300")))
        self.assertTrue(rows[0]["no"].startswith("#"))
        page = self.boss.get(reverse("customer_detail", args=[self.cust.pk])).content.decode()
        for text in ("إجمالي الفواتير", "إجمالي المرتجعات", "إجمالي الدفعات", "إجمالي الربح من العميل"):
            self.assertIn(text, page)
        self.assertNotIn("إجمالي الربح من العميل", self.sales.get(reverse("customer_detail", args=[self.cust.pk])).content.decode())
        pdf = self.boss.get(reverse("customer_statement_pdf", args=[self.cust.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        x = self.boss.get(reverse("customer_statement", args=[self.cust.pk, "xlsx"]))
        self.assertEqual(x.status_code, 200)


class SmallUiTests(SalesBase):
    def test_stock_count_delete_code_in_thermal_and_print_last(self):
        from trade.models import StockCount
        c = StockCount.objects.create(name="جرد تجربة")
        url = reverse("stock_count_action", args=[c.pk])
        self.assertContains(self.boss.get(reverse("stock_count_detail", args=[c.pk])), "حذف الجرد")
        self.sales.post(url, {"action": "delete"})
        self.assertTrue(StockCount.objects.filter(pk=c.pk).exists())           # من غير صلاحية
        self.boss.post(url, {"action": "delete"})
        self.assertFalse(StockCount.objects.filter(pk=c.pk).exists())
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 500}])
        page = self.sales.get(reverse("pos")).content.decode()
        self.assertIn("طباعة آخر فاتورة #" + str(r.json()["id"]), page)
        self.assertIn("بيع سريع", page)
        html = self.sales.get(r.json()["print_url"]).content.decode()
        self.assertNotIn("body.print-pos .sheet .c-code", html)               # الكود بيظهر في الحراري


class WarehouseTests(SalesBase):
    def setUp(self):
        super().setUp()
        from trade.models import Warehouse
        self.main, self.shop = Warehouse.main(), Warehouse.shop()

    def levels(self):
        from trade.models import level_map
        return (level_map(self.main, [self.v.pk]).get(self.v.pk, 0), level_map(self.shop, [self.v.pk]).get(self.v.pk, 0))

    def transfer(self, qty):
        from trade.models import StockTransfer, StockTransferItem
        t = StockTransfer.objects.create(from_warehouse=self.main, to_warehouse=self.shop)
        StockTransferItem.objects.create(transfer=t, variant=self.v, quantity=qty)
        return t

    def test_transfer_voucher_moves_stock_and_receipt(self):
        self.assertEqual(self.levels(), (50, 0))
        t = self.transfer(60)
        r = self.boss.post(reverse("dispatch_action", args=[t.pk]), {"action": "send"})
        self.assertEqual(self.levels(), (50, 0))                                  # الرصيد مش كفاية
        t.items.update(quantity=10)
        self.boss.post(reverse("dispatch_action", args=[t.pk]), {"action": "send"})
        self.assertEqual(self.levels(), (40, 10))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 50)          # الإجمالي زي ما هو
        self.boss.post(reverse("dispatch_action", args=[t.pk]), {"action": "receive", "received": "1"})
        t.refresh_from_db()
        self.assertEqual((t.received, t.received_by), (True, self.boss_u))
        page = self.boss.get(reverse("dispatch_print"), {"ids": t.pk})
        for text in ("إذن صرف", "H-1", "هودي", "ستوك المحل", "التصنيف"):
            self.assertContains(page, text)
        self.assertContains(self.boss.get(reverse("dispatch_list")), f"#{t.pk}")

    def test_sale_from_shop_stock(self):
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 500}], source="stock")
        self.assertIn("ستوك المحل", r.json()["error"])                           # الستوك فاضي
        self.transfer(5).send()
        r = self.sell(self.sales, 2, [{"box": self.box.pk, "amount": 1000}], source="stock")
        self.assertTrue(r.json()["ok"], r.content)
        self.assertEqual(self.levels(), (45, 3))
        self.assertEqual(self.box.balance, D("1000"))

    def test_sale_from_warehouse_prepare_and_deliver(self):
        from trade.models import SaleInvoice
        r = self.sell(self.sales, 3, [{"box": self.box.pk, "amount": 1500}], source="warehouse")
        d = r.json()
        self.assertTrue(d["ok"] and d["pending"], r.content)
        inv = SaleInvoice.objects.get()
        self.assertEqual((inv.is_confirmed, inv.fulfillment), (False, "preparing"))
        self.assertEqual(self.box.balance, D("0"))
        _wu, wh = login("store", "مدير مخزن")
        page = wh.get(reverse("prep_requests")).content.decode()
        self.assertIn(f"فاتورة #{inv.pk}", page)
        self.assertNotIn("1,500", page)                                          # من غير أسعار
        tr = inv.transfers.get()
        wh.post(reverse("prep_requests"), {"invoice": inv.pk, "ready": [str(i.pk) for i in tr.items.all()]})
        inv.refresh_from_db()
        self.assertEqual(inv.fulfillment, "ready")
        self.assertEqual(self.levels(), (47, 3))                                 # اتخصمت من المخزن ودخلت الستوك
        # المحجوز للفاتورة مش متاح للبيع من الستوك
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 500}], source="stock")
        self.assertIn("ستوك المحل 0", r.json()["error"])
        from trade.pending import pending_items
        self.assertEqual([i["count"] for i in pending_items(self.sales_u) if i["key"] == "deliveries"], [1])
        self.sales.post(reverse("deliveries"), {"invoice": inv.pk, "action": "delivering"})
        self.sales.post(reverse("deliveries"), {"invoice": inv.pk, "action": "delivered"})
        inv.refresh_from_db()
        self.assertEqual((inv.is_confirmed, inv.fulfillment), (True, "delivered"))
        self.assertEqual(self.levels(), (47, 0))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 47)
        self.assertEqual(self.box.balance, D("1500"))                            # الفلوس سمّعت وقت التسليم

    def test_purchase_into_shop(self):
        from trade.models import PurchaseInvoice, PurchaseItem, Supplier
        pi = PurchaseInvoice.objects.create(supplier=Supplier.objects.create(name="م"), date=timezone.localdate(),
                                            warehouse=self.shop)
        PurchaseItem.objects.create(invoice=pi, variant=self.v, quantity=4, unit_cost=D("150"))
        pi.confirm()
        self.assertEqual(self.levels(), (50, 4))


class NoCreatorPagesTests(SalesBase):
    def test_pages_work_when_invoice_has_no_creator(self):
        """فواتير قديمة/من لوحة الإدارة من غير "عملها": الصفحات ما تقعش"""
        from trade.fulfillment import open_request
        from trade.models import SaleInvoice, SaleItem
        inv = SaleInvoice.objects.create(date=timezone.localdate(), customer=self.cust, seller=self.seller)
        SaleItem.objects.create(invoice=inv, variant=self.v, quantity=1, unit_price=D("500"))
        open_request(inv)
        self.assertIsNone(inv.created_by)
        _wu, wh = login("store", "مدير مخزن")
        page = wh.get(reverse("prep_requests"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "طلبها —")
        self.assertEqual(self.boss.get(reverse("dispatch_list")).status_code, 200)
        self.assertEqual(self.boss.get(reverse("deliveries")).status_code, 200)
        self.assertEqual(self.boss.get(reverse("mission_approvals")).status_code, 200)



class DiscountAndLeaveTests(SalesBase):
    def test_discount_cap_and_percent_saved(self):
        r = self.sell(self.sales, 2, [{"box": self.box.pk, "amount": 850}], discount=15, discount_type="percent")
        self.assertIn("أقصى خصم 10%", r.json()["error"])
        r = self.sell(self.sales, 2, [{"box": self.box.pk, "amount": 900}], discount=10, discount_type="percent")
        self.assertTrue(r.json()["ok"], r.content)
        self.assertEqual(SaleInvoice.objects.get().discount, D("100"))
        r = self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 800}], discount=20, discount_type="percent")
        self.assertTrue(r.json()["ok"], r.content)                                  # مدير الحسابات
        # لوحة الإدارة: النسبة بتتحول مبلغ في الفاتورة
        url = reverse("admin:trade_saleinvoice_add")
        base = {"customer": self.cust.pk, "date": timezone.localdate().isoformat(), "pay_method": "cash",
                "pay_box": self.box.pk, "channel": "retail", "seller": "", "discount": "", "discount_percent": "5",
                "notes": "", "delivery": "customer", "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0", "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1",
                "items-0-color": "أسود", "items-0-size": "L", "items-0-quantity": "2", "items-0-unit_price": "500"}
        self.assertEqual(self.boss.post(url, base).status_code, 302)
        self.assertEqual(SaleInvoice.objects.order_by("-id").first().discount, D("50"))
        sales_admin = self.sales.post(url, {**base, "discount_percent": "12"})
        self.assertContains(sales_admin, "أقصى خصم 10%")

    def test_leave_balance(self):
        from trade.models import EmployeeProfile, LeaveRequest
        EmployeeProfile.objects.create(user=self.sales_u, annual_leave_days=3)
        self.assertContains(self.sales.get(reverse("leaves")), "<b>3</b> يوم من 3")
        d = timezone.localdate() + timedelta(days=3)               # الطلب قبلها بيومين
        self.sales.post(reverse("leave_request"), {"kind": "annual", "start_date": d.isoformat(),
                                                   "end_date": (d + timedelta(days=4)).isoformat()})
        self.assertFalse(LeaveRequest.objects.exists())                             # 5 أيام أكتر من الرصيد
        self.sales.post(reverse("leave_request"), {"kind": "annual", "start_date": d.isoformat(),
                                                   "end_date": (d + timedelta(days=1)).isoformat()})
        lv = LeaveRequest.objects.get()
        lv.status = LeaveRequest.APPROVED
        lv.save()
        page = self.sales.get(reverse("leaves")).content.decode()
        if d.year == timezone.localdate().year:
            self.assertIn("<b>1</b> يوم من 3", page)

    def test_monthly_leave_and_optional_limits(self):
        from trade.models import EmployeeProfile, LeaveRequest
        prof = EmployeeProfile.objects.create(user=self.sales_u, annual_leave_days=None)   # السنوية من غير حد
        page = self.sales.get(reverse("leaves")).content.decode()
        self.assertIn("<b>4</b> يوم من 4", page)                                         # الشهرية افتراضي 4
        self.assertIn("من غير حد", page)
        t = timezone.localdate()
        first = date(t.year + (t.month + 1) // 12, (t.month + 1) % 12 + 1, 1)          # أول الشهر اللي بعد الجاي
        go = lambda kind, n: self.sales.post(reverse("leave_request"), {
            "kind": kind, "start_date": first.isoformat(), "end_date": (first + timedelta(days=n - 1)).isoformat()})
        go("monthly", 5)
        self.assertFalse(LeaveRequest.objects.exists())                                  # 5 أيام أكتر من 4
        go("monthly", 4)
        self.assertEqual(LeaveRequest.objects.get().kind, "monthly")
        go("annual", 25)                                                                 # من غير حد: بيتقبل
        self.assertEqual(LeaveRequest.objects.filter(kind="annual").count(), 1)
        prof.monthly_leave_days = None
        prof.save()
        go("monthly", 6)
        self.assertEqual(LeaveRequest.objects.filter(kind="monthly").count(), 2)

    def test_stock_count_print_sheet_has_no_system_qty(self):
        from trade.models import StockCount
        c = StockCount.objects.create(name="ج")
        _wu, wh = login("store2", "موظف مخزن")
        self.assertContains(wh.get(reverse("stock_count_detail", args=[c.pk])), "طباعة ورقة الجرد")
        page = wh.get(reverse("stock_count_print", args=[c.pk])).content.decode()
        self.assertIn(self.v.model.code, page)
        self.assertIn("العدد الفعلي", page)
        self.assertNotIn(">50<", page)                                                     # من غير رصيد السيستم
        self.assertNotIn(self.v.model.code, wh.get(reverse("stock_count_print", args=[c.pk]), {"q": "مفيش"}).content.decode())

    def test_treasury_total_and_blind_count(self):
        from trade.models import StockCount
        self.assertContains(self.boss.get(reverse("treasury")), "إجمالي الخزن")
        c = StockCount.objects.create(name="ج")
        _wu, wh = login("store", "موظف مخزن")
        page = wh.get(reverse("stock_count_detail", args=[c.pk])).content.decode()
        self.assertIn('"system": null', page)
        self.assertIn('"system": 50', self.boss.get(reverse("stock_count_detail", args=[c.pk])).content.decode())
        inv = self.sales.get(reverse("inventory_detail", args=[self.v.model_id])).content.decode()
        self.assertNotIn("قيمة المخزون", inv)
        self.assertIn("قيمة المخزون", self.boss.get(reverse("inventory_detail", args=[self.v.model_id])).content.decode())


class ReturnReceiptAndCancelTests(SalesBase):
    def test_sale_return_waits_for_warehouse_and_goes_to_chosen_store(self):
        from trade.models import SaleReturn, SaleReturnItem, Warehouse, level_map
        self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 1000}])
        inv = SaleInvoice.objects.get()
        shop = Warehouse.shop()
        ret = SaleReturn.objects.create(invoice=inv, refund_mode="box", refund_box=self.box, warehouse=shop,
                                        reason="مقاس")
        SaleReturnItem.objects.create(return_doc=ret, sale_item=inv.items.get(), quantity=1)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 48)            # لسه ما اتأكدش
        _wu, wh = login("store", "مدير مخزن")
        self.assertContains(wh.get(reverse("return_receipts")), f"مرتجع عميل #{ret.pk}")
        self.assertEqual(self.sales.get(reverse("return_receipts")).status_code, 403)
        wh.post(reverse("return_receipts"), {"kind": "sale", "pk": ret.pk})
        ret.refresh_from_db()
        self.assertTrue(ret.is_confirmed)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 49)
        self.assertEqual(level_map(shop, [self.v.pk]).get(self.v.pk), 1)              # رجع ستوك المحل
        self.assertEqual(self.box.balance, D("500"))                                  # 1000 − 500 رد

    def test_purchase_return_from_chosen_store(self):
        from trade.models import PurchaseReturn, PurchaseReturnItem, Supplier, Warehouse
        shop = Warehouse.shop()
        ret = PurchaseReturn.objects.create(supplier=Supplier.objects.create(name="م"), warehouse=shop)
        PurchaseReturnItem.objects.create(return_doc=ret, variant=self.v, quantity=2, unit_cost=D("200"))
        _wu, wh = login("store", "مدير مخزن")
        r = wh.post(reverse("return_receipts"), {"kind": "purchase", "pk": ret.pk}, follow=True)
        self.assertContains(r, "أقل من المرتجع")                                   # ستوك المحل فاضي
        ret.warehouse = None
        ret.save()
        wh.post(reverse("return_receipts"), {"kind": "purchase", "pk": ret.pk})
        ret.refresh_from_db()
        self.assertTrue(ret.is_confirmed)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 48)

    def test_cancel_returns_stock_and_money(self):
        r = self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 300}, {"box": "account", "amount": 700}])
        inv = SaleInvoice.objects.get(pk=r.json()["id"])
        self.assertEqual((Variant.objects.get(pk=self.v.pk).quantity, self.box.balance, self.balance()),
                         (48, D("300"), D("700")))
        changelist = reverse("admin:trade_saleinvoice_changelist")
        self.sales.post(changelist, {"action": "cancel_sales", "_selected_action": [inv.pk]})
        inv.refresh_from_db()
        self.assertFalse(inv.is_cancelled)                                           # السيلز مينفعش
        self.boss.post(changelist, {"action": "cancel_sales", "_selected_action": [inv.pk]})
        inv.refresh_from_db()
        self.assertTrue(inv.is_cancelled)
        self.assertEqual((Variant.objects.get(pk=self.v.pk).quantity, self.box.balance, self.balance()),
                         (50, D("0"), D("0")))
        self.assertContains(self.boss.get(reverse("sale_print", args=[inv.pk])), "ملغية")
        self.assertEqual(self.boss.post(reverse("admin:trade_saleinvoice_delete", args=[inv.pk]), {"post": "yes"}).status_code, 403)


class ResetTestDataTests(SalesBase):
    def test_reset_keeps_users_and_settings(self):
        from django.contrib.auth.models import Group, User
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from trade.models import ActivityLog, CashEntry, Supplier, Warehouse
        r = self.sell(self.sales, 2, [{"box": self.box.pk, "amount": 1000}])
        self.assertTrue(r.json()["ok"], r.content)
        Supplier.objects.create(name="مورد")
        users, groups, boxes = User.objects.count(), Group.objects.count(), CashBox.objects.count()
        with self.assertRaises(CommandError):                   # من غير --yes مفيش حاجة بتتمسح
            call_command("reset_test_data", stdout=io.StringIO())
        self.assertTrue(SaleInvoice.objects.exists())
        call_command("reset_test_data", "--yes", "--keep-parties", "--no-backup", stdout=io.StringIO())
        self.assertFalse(SaleInvoice.objects.exists() or Variant.objects.exists() or CashEntry.objects.exists()
                         or ActivityLog.objects.exists())
        self.assertTrue(Customer.objects.exists() and Supplier.objects.exists())
        call_command("reset_test_data", "--yes", "--no-backup", stdout=io.StringIO())
        self.assertFalse(Customer.objects.exists() or Supplier.objects.exists())
        self.assertEqual((User.objects.count(), Group.objects.count(), CashBox.objects.count()), (users, groups, boxes))
        self.assertTrue(Warehouse.objects.exists() and Seller.objects.exists())
        self.assertTrue(self.boss_u.has_perm("trade.approve_saleinvoice"))


class ResetPageTests(SalesBase):
    def test_reset_page_superuser_only_and_needs_password_and_word(self):
        from django.contrib.auth.models import User
        from trade.models import ActivityLog
        r = self.sell(self.sales, 1, [{"box": self.box.pk, "amount": 500}])
        self.assertTrue(r.json()["ok"], r.content)
        url = reverse("reset_data")
        self.assertEqual(self.boss.get(url).status_code, 403)            # مدير الحسابات مش أدمن
        admin_u = User.objects.create_superuser("root", password="pw-root-1")
        from django.test import Client
        c = Client()
        c.force_login(admin_u)
        page = c.get(url).content.decode()
        self.assertIn("فواتير", page)
        from pathlib import Path
        from unittest import mock
        # النسخة الاحتياطية الحقيقية بتستنى قفل المعاملة بتاعة TestCase، فبنبدّلها هنا بس
        with mock.patch("trade.management.commands.backup_db.make_backup", return_value=Path("/x/spirit-backup.tar.gz")):
            c.post(url, {"password": "غلط", "confirm": "امسح"})
            self.assertTrue(SaleInvoice.objects.exists())
            c.post(url, {"password": "pw-root-1", "confirm": "امسحي"})
            self.assertTrue(SaleInvoice.objects.exists())
            r = c.post(url, {"password": "pw-root-1", "confirm": "امسح", "keep_parties": "1"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(SaleInvoice.objects.exists() or Variant.objects.exists())
        self.assertTrue(Customer.objects.exists())
        self.assertTrue(User.objects.filter(username="root").exists() and User.objects.filter(username="boss").exists())
        self.assertIn("اتمسحت بيانات التجربة", ActivityLog.objects.get().text)


class ItemCodeEverywhereTests(SalesBase):
    def test_variant_name_has_code_in_purchase_invoice(self):
        from trade.models import PurchaseInvoice, PurchaseItem, Supplier
        self.assertTrue(str(self.v).startswith("H-1 — هودي"))
        inv = PurchaseInvoice.objects.create(supplier=Supplier.objects.create(name="مصنع"), date=timezone.localdate())
        PurchaseItem.objects.create(invoice=inv, variant=self.v, quantity=5, unit_cost=D("100"))
        page = self.boss.get(reverse("admin:trade_purchaseinvoice_change", args=[inv.pk])).content.decode()
        self.assertIn("كود الصنف", page)
        self.assertIn('<option value="H-1" selected>H-1 — هودي</option>', page)

    def test_purchase_items_by_code(self):
        """بند التوريد بالكود + اللون والمقاس، والكمية مالهاش حد (مش زي البيع)"""
        from trade.models import PurchaseInvoice, Supplier
        sup = Supplier.objects.create(name="مصنع")
        data = {"supplier": sup.pk, "date": timezone.localdate().isoformat(), "notes": "",
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
                "items-0-model_code": "H-1", "items-0-color": "أسود", "items-0-size": "L",
                "items-0-quantity": "500", "items-0-unit_cost": "", "items-0-sale_price": "550",
                "items-0-wholesale_price": "450"}
        r = self.boss.post(reverse("admin:trade_purchaseinvoice_add"), data)
        self.assertEqual(r.status_code, 302, r.content.decode()[:3000])
        it = PurchaseInvoice.objects.get().items.get()
        self.assertEqual((it.variant_id, it.quantity, it.unit_cost), (self.v.pk, 500, D("200")))   # التكلفة افتراضي


class BlindPurchaseReceiptTests(SalesBase):
    """مدير المخزن بيستلم التوريد من غير ما يشوف الكمية: مطابق = الفاتورة بتتأكد، فرق = المحاسب بيتبلّغ"""

    def make_invoice(self, qty=10):
        from trade.models import PurchaseInvoice, PurchaseItem, Supplier
        inv = PurchaseInvoice.objects.create(supplier=Supplier.objects.create(name="مصنع"), date=timezone.localdate())
        it = PurchaseItem.objects.create(invoice=inv, variant=self.v, quantity=qty, unit_cost=D("200"))
        return inv, it

    def test_blind_receipt(self):
        from trade.models import ActivityLog
        from trade.roles import ROLE_WAREHOUSE_MANAGER
        _w, wm = login("wm", ROLE_WAREHOUSE_MANAGER)
        inv, it = self.make_invoice(qty=10)
        url = reverse("purchase_receipts")
        page = wm.get(url).content.decode()
        self.assertIn("H-1", page)
        self.assertNotIn('value="10"', page)                                   # الكمية مش ظاهرة
        self.assertEqual(self.sales.get(url).status_code, 403)
        wm.post(url, {"pk": inv.pk, f"q_{it.pk}": 9})                          # فرق
        inv.refresh_from_db()
        self.assertEqual((inv.is_confirmed, inv.receipt_status), (False, "diff"))
        msg = ActivityLog.objects.filter(audience="accountant").first().text
        self.assertIn("الفاتورة 10 — المخزن عدّ 9", msg)
        self.assertIn("H-1", wm.get(url).content.decode())                     # يقدر يعيد العد
        wm.post(url, {"pk": inv.pk, f"q_{it.pk}": 10})                         # مطابق
        inv.refresh_from_db()
        self.assertEqual((inv.is_confirmed, inv.receipt_status), (True, "ok"))
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 60)       # 50 + 10
        self.assertNotIn("H-1", wm.get(url).content.decode())
        admin_page = self.boss.get(reverse("admin:trade_purchaseinvoice_changelist")).content.decode()
        self.assertIn("✓ مطابق", admin_page)


class ModelSupplierLinkTests(SalesBase):
    """الصنف مربوط بمورده: من أول فاتورة توريد، أو من تكويد الصنف"""

    def test_purchase_confirm_and_coding_link_supplier(self):
        from trade.models import PurchaseInvoice, PurchaseItem, Supplier
        a, b = Supplier.objects.create(name="مصنع أ"), Supplier.objects.create(name="مصنع ب")
        self.v.sale_price = D("500")
        self.v.save()
        inv = PurchaseInvoice.objects.create(supplier=a, date=timezone.localdate())
        PurchaseItem.objects.create(invoice=inv, variant=self.v, quantity=5, unit_cost=D("200"))
        inv.confirm()
        self.assertEqual(ClothingModel.objects.get(pk=self.v.model_id).supplier, a)
        inv2 = PurchaseInvoice.objects.create(supplier=b, date=timezone.localdate())
        PurchaseItem.objects.create(invoice=inv2, variant=self.v, quantity=5, unit_cost=D("200"))
        inv2.confirm()
        self.assertEqual(ClothingModel.objects.get(pk=self.v.model_id).supplier, a)   # الأول بيفضل
        m = self.v.model
        r = self.boss.post(reverse("code_item_edit", args=[m.pk]), {
            "code": m.code, "name": m.name, "category": "sweatshirt", "sizes": "L", "colors": "أسود",
            "series": "L, L, L", "supplier": b.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ClothingModel.objects.get(pk=m.pk).supplier, b)                # بيتغير من التكويد
        self.assertIn(f'<option value="{b.pk}" selected>مصنع ب</option>',
                      self.boss.get(reverse("code_item_edit", args=[m.pk])).content.decode())


class VariantStockEditTests(SalesBase):
    def test_manual_stock_edit(self):
        from trade.models import ActivityLog
        url = reverse("admin:trade_variant_change", args=[self.v.pk])
        page = self.boss.get(url).content.decode()
        self.assertIn("تعديل الكمية بالمخزن", page)
        self.assertNotIn("تعديل الكمية بالمخزن", self.sales.get(url).content.decode())   # السيلز لأ
        data = {"model": self.v.model_id, "size": "L", "color": "أسود", "barcode": "", "sale_price": "500",
                "wholesale_price": "400", "set_quantity": "42", "set_reason": ""}
        r = self.boss.post(url, data)
        self.assertEqual(r.status_code, 200)                                     # من غير سبب: مرفوض
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 50)
        data["set_reason"] = "جرد يدوي"
        r = self.boss.post(url, data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Variant.objects.get(pk=self.v.pk).quantity, 42)
        self.assertIn("من 50 لـ 42 (-8)", ActivityLog.objects.filter(audience="accountant").first().text)


class LumpManualColorTests(SalesBase):
    """الصنف المجمّع في فاتورة البيع: اللون بيتكتب باليد، والكمية بتتخصم من رصيد المجمّع"""

    def test_manual_color_on_lump(self):
        from trade.models import SaleInvoice
        lump = Variant.objects.create(model=self.v.model, size="مجمّع", color="", sale_price=D("500"),
                                      wholesale_price=D("400"))
        Variant.objects.filter(pk=lump.pk).update(quantity=30)
        url = reverse("admin:trade_saleinvoice_add")
        base = {"customer": self.cust.pk, "seller": self.seller.pk, "channel": "retail", "date": timezone.localdate().isoformat(),
                "pay_method": "credit", "pay_box": "", "discount": "0", "discount_percent": "", "notes": "", "delivery": "customer",
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0", "items-MAX_NUM_FORMS": "1000",
                "items-0-model_code": "H-1", "items-0-color": "", "items-0-size": "مجمّع", "items-0-quantity": "4",
                "items-0-unit_price": "500"}
        r = self.boss.post(url, base)
        self.assertContains(r, "اكتب اللون")                                        # من غير لون: مرفوض
        r = self.boss.post(url, {**base, "items-0-manual_color": "زيتي"})
        self.assertEqual(r.status_code, 302, r.content.decode()[:2000])
        inv = SaleInvoice.objects.order_by("-id").first()
        item = inv.items.get()
        self.assertEqual((item.variant_id, item.manual_color, item.color_label), (lump.pk, "زيتي", "زيتي"))
        inv.confirm()
        self.assertEqual(Variant.objects.get(pk=lump.pk).quantity, 26)               # اتخصم من المجمّع
        page = self.boss.get(reverse("sale_print", args=[inv.pk])).content.decode()
        self.assertIn("زيتي", page)
        # المقاس العادي: اللون اليدوي بيتشال
        r = self.boss.post(url, {**base, "items-0-size": "L", "items-0-color": "أسود", "items-0-manual_color": "أحمر"})
        self.assertEqual(SaleInvoice.objects.order_by("-id").first().items.get().manual_color, "")


class PaymentOptionsTests(SalesBase):
    """شحن بمقابل (عهدة على شركة الشحن + تم التحصيل)، أكتر من طريقة دفع، تغيير البائع، والبحث في التكويد"""

    def post_invoice(self, method, qty=1, **extra):
        url = reverse("admin:trade_saleinvoice_add")
        data = {"customer": self.cust.pk, "seller": self.seller.pk, "channel": "retail",
                "date": timezone.localdate().isoformat(), "pay_method": method, "pay_box": "", "pay_split": "",
                "discount": "0", "discount_percent": "", "notes": "", "delivery": "shipping",
                "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1", "items-0-color": "أسود",
                "items-0-size": "L", "items-0-quantity": str(qty), "items-0-unit_price": "500", **extra}
        r = self.boss.post(url, data)
        self.assertEqual(r.status_code, 302, r.content.decode()[:3000])
        return SaleInvoice.objects.order_by("-id").first()

    def confirm(self, inv):
        self.boss.post(reverse("admin:trade_saleinvoice_changelist"),
                       {"action": "confirm_sales", "_selected_action": [inv.pk]})
        inv.refresh_from_db()
        return inv

    def test_shipping_custody_then_collect(self):
        from trade.models import CashEntry
        ship = CashBox.objects.get(method="shipping")
        inv = self.confirm(self.post_invoice("shipping", 2, pay_box=ship.pk))
        self.assertTrue(inv.is_confirmed)
        self.assertEqual(ship.balance, D("1000"))                                  # عهدة على شركة الشحن
        page = self.boss.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode()
        self.assertIn("تم التحصيل", page)
        r = self.boss.post(reverse("sale_shipping_collect", args=[inv.pk]), {"collect_box": self.box.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual((ship.balance, self.box.balance), (D("0"), D("1000")))
        self.assertIn("اتحصّلت", self.boss.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode())
        self.boss.post(reverse("sale_shipping_collect", args=[inv.pk]), {"collect_box": self.box.pk})
        self.assertEqual(self.box.balance, D("1000"))                              # مرة واحدة بس
        _wu, wh = login("store3", "موظف مخزن")
        self.assertEqual(wh.post(reverse("sale_shipping_collect", args=[inv.pk]),
                                 {"collect_box": self.box.pk}).status_code, 403)
        from trade.models import cancel_sale_invoice
        cancel_sale_invoice(inv)                                                   # الإلغاء بيسحب من الخزنة اللي استلمت
        self.assertEqual((ship.balance, self.box.balance), (D("0"), D("0")))
        self.assertTrue(CashEntry.objects.filter(invoice=inv, kind="transfer").exists())

    def test_split_payment_cash_and_instapay(self):
        insta = CashBox.objects.filter(method="instapay", is_active=True).first()
        split = json.dumps([{"box": self.box.pk, "amount": 300}, {"box": insta.pk, "amount": 200}])
        inv = self.confirm(self.post_invoice("split", 1, pay_split=split))
        self.assertTrue(inv.is_confirmed)
        self.assertEqual((inv.payment_type, self.box.balance, insta.balance), ("cash", D("300"), D("200")))
        # أقل من الفاتورة لعميل آجل: الباقي على حسابه
        split = json.dumps([{"box": self.box.pk, "amount": 100}])
        inv = self.confirm(self.post_invoice("split", 1, pay_split=split))
        self.assertEqual((inv.payment_type, inv.account_amount), ("credit", D("400")))
        self.assertEqual(self.balance(), D("400"))
        # بيفتح تاني على "أكتر من طريقة"
        page = self.boss.get(reverse("admin:trade_saleinvoice_change", args=[inv.pk])).content.decode()
        self.assertIn('value="split" selected', page)

    def test_accounts_manager_can_change_seller_on_invoice(self):
        other = Seller.objects.exclude(pk=self.seller.pk).first()
        inv = self.post_invoice("credit", seller=other.pk)
        self.assertEqual(inv.seller_id, other.pk)
        r = self.sales.get(reverse("admin:trade_saleinvoice_add"))
        if r.status_code == 200:                                                   # السيلز: بائع العميل بيتثبت
            from trade.sale_admin import can_change_seller
            self.assertFalse(can_change_seller(self.sales_u))

    def test_coding_search_by_name_phone_code(self):
        from trade.models import Supplier
        url = reverse("code_customer")
        self.assertContains(self.boss.get(url, {"q": "تاجر"}), f"كود {self.cust.pk}")
        self.assertContains(self.boss.get(url, {"q": "01011111111"}), "تاجر")
        self.assertContains(self.boss.get(url, {"q": str(self.cust.pk)}), "تاجر")
        self.assertContains(self.boss.get(url, {"q": "مفيش حد"}), "مفيش نتايج")
        s = Supplier.objects.create(name="مصنع النور", phone="01222222222", other_phones="01555555555")
        self.assertContains(self.boss.get(reverse("code_supplier"), {"q": "01555555555"}), "مصنع النور")
        self.assertContains(self.boss.get(reverse("suppliers"), {"q": str(s.pk)}), "مصنع النور")

    def test_purchase_invoice_split_payment(self):
        from trade.models import PurchaseInvoice, Supplier
        s = Supplier.objects.create(name="مورد", phone="01222222222")
        wallet = CashBox.objects.filter(method="wallet", is_active=True).first()
        url = reverse("admin:trade_purchaseinvoice_add")
        split = json.dumps([{"box": self.box.pk, "amount": 1000}, {"box": wallet.pk, "amount": 500}])
        data = {"supplier": s.pk, "date": timezone.localdate().isoformat(), "warehouse": "", "notes": "",
                "pay_split": split, "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1", "items-0-color": "أسود",
                "items-0-size": "L", "items-0-quantity": "10", "items-0-unit_cost": "200"}
        r = self.boss.post(url, data)
        self.assertEqual(r.status_code, 302, r.content.decode()[:3000])
        inv = PurchaseInvoice.objects.get()
        self.assertEqual(len(inv.payment_plan), 2)
        self.assertEqual(self.box.balance, D("0"))                                 # لسه ما اتأكدتش
        inv.confirm()
        self.assertEqual((self.box.balance, wallet.balance), (D("-1000"), D("-500")))
        self.assertEqual(s.balance, D("500"))                                      # 2000 - 1500 مدفوع


class ReturnExpenseShippingTests(SalesBase):
    """مرتجع العميل من غير فاتورة/خصم + رد الفلوس بأكتر من طريقة، المصروف بالعهدة، ورصيد شركة الشحن"""

    def ret_post(self, **extra):
        data = {"customer": self.cust.pk, "invoice": "", "date": timezone.localdate().isoformat(), "reason": "",
                "refund_mode": "box", "refund_box": "", "delivery": "customer", "notes": "", "discount": "",
                "refund_split": "", "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1", "items-0-color": "أسود",
                "items-0-size": "L", "items-0-quantity": "1", **extra}
        return self.boss.post(reverse("admin:trade_salereturn_add"), data)

    def test_return_without_invoice_and_split_refund(self):
        from datetime import timedelta
        from trade.models import SaleReturn
        self.sell(self.boss, 2, [{"box": self.box.pk, "amount": 1000}])
        inv = SaleInvoice.objects.get()
        SaleInvoice.objects.filter(pk=inv.pk).update(date=timezone.localdate() - timedelta(days=900))   # فاتورة قديمة
        page = self.boss.get(reverse("admin:trade_salereturn_add")).content.decode()
        data = json.loads(page.split('id="item-data" type="application/json">')[1].split("</script>")[0])
        self.assertIn("H-1", data["customers"][str(self.cust.pk)])                  # بتظهر حتى لو قديمة
        insta = CashBox.objects.filter(method="instapay", is_active=True).first()
        split = json.dumps([{"box": self.box.pk, "amount": 300}, {"box": insta.pk, "amount": 200}])
        r = self.ret_post(refund_split=split)
        self.assertEqual(r.status_code, 302, r.content.decode()[:3000])
        ret = SaleReturn.objects.get()
        self.assertEqual((ret.invoice_id, ret.discount, len(ret.refund_plan)), (inv.pk, D("0"), 2))
        ret.confirm()
        self.assertEqual((self.box.balance, insta.balance), (D("700"), D("-200")))
        # من غير عميل ولا فاتورة: مرفوض
        r = self.ret_post(customer="")
        self.assertContains(r, "اختار العميل")

    def test_expense_with_box_name_description(self):
        from trade.models import Expense
        before = self.box.balance
        self.boss.post(reverse("quick_expense"), {"title": "كهربا", "amount": "150", "date": timezone.localdate().isoformat(),
                                                  "name": "أحمد", "box": self.box.pk, "description": "فاتورة شهر 12"})
        e = Expense.objects.get()
        self.assertEqual((e.name, e.box_id, e.description), ("أحمد", self.box.pk, "فاتورة شهر 12"))
        self.assertEqual(self.box.balance, before - D("150"))
        e.amount = D("100")
        e.save()
        self.assertEqual(self.box.balance, before - D("100"))                       # التعديل بيتحدث مش بيتكرر
        e.delete()
        self.assertEqual(self.box.balance, before)
        self.assertEqual(self.boss.get(reverse("admin:trade_expense_add")).status_code, 200)

    def test_shipping_balance_in_treasury_and_nightly(self):
        from trade.management.commands.nightly import summary
        from trade.treasury import record_sale_payments
        ship = CashBox.objects.get(method="shipping")
        self.sell(self.boss, 1, [{"box": self.box.pk, "amount": 500}])
        inv = SaleInvoice.objects.get()
        inv.payment_plan = [{"box": ship.pk, "name": ship.name, "amount": "500", "shipping": True}]
        inv.save()
        record_sale_payments(inv, [(ship, D("500"))])
        page = self.boss.get(reverse("treasury")).content.decode()
        self.assertIn("رصيد شركة الشحن", page)
        self.assertIn(f"#{inv.pk}", page)
        self.assertIn("رصيد شركة الشحن: 500", summary(timezone.localdate()))


class UpdateAnnounceTests(SalesBase):
    def test_update_message_sent_once(self):
        from unittest import mock
        from trade import updates
        from trade.models import ActivityLog
        import tempfile, pathlib
        state = pathlib.Path(tempfile.mkdtemp()) / "sha"
        with mock.patch.object(updates, "STATE", state):
            text = updates.announce_update(force=True)
            self.assertIn("السيستم اتحدّث", text)
            self.assertTrue(ActivityLog.objects.filter(text__contains="السيستم اتحدّث").exists())
            self.assertEqual(updates.announce_update(), "")                       # وقت الاختبارات مابيبعتش
            head = state.read_text()
            prev = updates._git("rev-parse", "HEAD~3")
            self.assertGreaterEqual(updates.update_message(prev, head).count("\n• ") + 1, 1)


class ChequeTests(PaymentOptionsTests):
    """الدفع بشيك (رقم + تاريخ + بنك) في البيع والتوريد والتحصيل وسداد المورد، وتقرير الشيكات والتنبيه"""

    def setUp(self):
        super().setUp()
        self.cin = CashBox.objects.get(name="شيكات واردة (تحت التحصيل)")
        self.cout = CashBox.objects.get(name="شيكات صادرة")
        self.bank = CashBox.objects.filter(method="bank", is_active=True).first()
        self.due = timezone.localdate() + timedelta(days=3)

    def chq(self, no="1001"):
        return {"no": no, "date": self.due.isoformat(), "bank": "بنك مصر"}

    def test_sale_invoice_cheque_and_split(self):
        from trade.models import Cheque
        r = self.boss.post(reverse("admin:trade_saleinvoice_add"), {
            "customer": self.cust.pk, "seller": self.seller.pk, "channel": "retail", "date": timezone.localdate().isoformat(),
            "pay_method": "cheque", "pay_box": self.cin.pk, "pay_split": "", "discount": "0", "notes": "",
            "delivery": "shipping", "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1", "items-0-color": "أسود", "items-0-size": "L",
            "items-0-quantity": "1", "items-0-unit_price": "500"})
        self.assertContains(r, "رقم الشيك وتاريخه")                               # من غير بيانات الشيك: مرفوض
        inv = self.confirm(self.post_invoice("cheque", 1, pay_box=self.cin.pk, cheque_no="77", cheque_date=self.due.isoformat(),
                                             cheque_bank="CIB"))
        c = Cheque.objects.get()
        self.assertEqual((c.direction, c.number, c.amount, c.customer_id, self.cin.balance), ("in", "77", D("500"), self.cust.pk, D("500")))
        split = json.dumps([{"box": self.box.pk, "amount": 200}, {"box": self.cin.pk, "amount": 300, "cheque": self.chq("88")}])
        self.confirm(self.post_invoice("split", 1, pay_split=split))
        self.assertEqual(Cheque.objects.get(number="88").amount, D("300"))
        from trade.models import cancel_sale_invoice
        cancel_sale_invoice(inv)                                                   # الإلغاء بيقفل الشيك
        self.assertEqual(Cheque.objects.get(number="77").status, "bounced")

    def test_payments_report_clear_bounce_and_alert(self):
        from trade.models import Cheque, Supplier
        from trade.treasury import cheque_alerts
        self.confirm(self.post_invoice("credit", 2))                               # عليه 1000
        url = reverse("treasury_action")
        self.boss.post(url, {"action": "customer_pay", "customer": self.cust.pk, "box": self.cin.pk, "amount": "400"})
        self.assertFalse(Cheque.objects.exists())                                  # ناقص بيانات الشيك
        self.boss.post(url, {"action": "customer_pay", "customer": self.cust.pk, "box": self.cin.pk, "amount": "400",
                             "cheque_no": "5", "cheque_date": self.due.isoformat(), "cheque_bank": "الأهلي"})
        self.boss.post(url, {"action": "customer_pay", "customer": self.cust.pk, "box": self.cin.pk, "amount": "300",
                             "cheque_no": "6", "cheque_date": "2027-08-01", "cheque_bank": "الأهلي"})
        self.assertEqual(self.balance(), D("300"))
        sup = Supplier.objects.create(name="مورد شيكات", phone="01000000077")
        self.boss.post(url, {"action": "supplier_pay", "supplier": sup.pk, "kind": "pay", "box": self.cout.pk, "amount": "250",
                             "cheque_no": "S1", "cheque_date": self.due.isoformat(), "cheque_bank": "QNB"})
        self.assertEqual(Cheque.objects.get(number="S1").direction, "out")
        page = self.boss.get(reverse("cheques"), {"year": self.due.year}).content.decode()
        for t in ("5", "S1", "مستحق تحصيله"):
            self.assertIn(t, page)
        self.assertEqual(self.boss.get(reverse("cheques"), {"export": "xlsx"}).status_code, 200)
        self.assertEqual(cheque_alerts(), 2)                                       # 5 و S1 خلال 5 أيام (6 بعدين)
        self.assertEqual(cheque_alerts(), 0)                                       # مرة واحدة
        c5 = Cheque.objects.get(number="5")
        self.boss.post(reverse("cheque_action", args=[c5.pk]), {"do": "clear", "box": self.bank.pk})
        self.assertEqual((self.cin.balance, self.bank.balance), (D("300"), D("400")))
        c6 = Cheque.objects.get(number="6")
        self.boss.post(reverse("cheque_action", args=[c6.pk]), {"do": "bounce"})
        self.assertEqual((self.cin.balance, self.balance()), (D("0"), D("600")))   # المديونية رجعت
        s1 = Cheque.objects.get(number="S1")
        self.boss.post(reverse("cheque_action", args=[s1.pk]), {"do": "clear", "box": self.bank.pk})
        self.assertEqual((self.cout.balance, self.bank.balance), (D("0"), D("150")))
        self.assertEqual(self.sales.get(reverse("cheques")).status_code, 403)

    def test_purchase_split_with_cheque(self):
        from trade.models import Cheque, PurchaseInvoice, Supplier
        s = Supplier.objects.create(name="مورد", phone="01222222299")
        split = json.dumps([{"box": self.cout.pk, "amount": 2000, "cheque": self.chq("P9")}])
        data = {"supplier": s.pk, "date": timezone.localdate().isoformat(), "warehouse": "", "notes": "",
                "pay_split": split, "items-TOTAL_FORMS": "1", "items-INITIAL_FORMS": "0", "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000", "items-0-model_code": "H-1", "items-0-color": "أسود",
                "items-0-size": "L", "items-0-quantity": "10", "items-0-unit_cost": "200"}
        r = self.boss.post(reverse("admin:trade_purchaseinvoice_add"), data)
        self.assertEqual(r.status_code, 302, r.content.decode()[:2000])
        PurchaseInvoice.objects.get().confirm()
        c = Cheque.objects.get()
        self.assertEqual((c.direction, c.number, c.supplier_id, c.amount), ("out", "P9", s.pk, D("2000")))
        bad = json.dumps([{"box": self.cout.pk, "amount": 100, "cheque": {"no": "", "date": "", "bank": ""}}])
        self.assertContains(self.boss.post(reverse("admin:trade_purchaseinvoice_add"), {**data, "pay_split": bad}),
                            "رقم الشيك")
