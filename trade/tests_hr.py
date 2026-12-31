import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.db.models import F
from django.utils import timezone

from trade.models import (ActivityLog, Attendance, CashBox, CashEntry, ClothingModel, EmployeeProfile,
                          EmployeeTxn, Expense, LeaveRequest, Mission, OnlineOrder, PurchaseInvoice,
                          PurchaseItem, SaleInvoice, SaleItem, Seller, StockCount, Supplier, Variant)
from trade.payroll import approve_payroll, balance, month_stats
from trade.roles import ROLE_ACCOUNTS_MANAGER

D = Decimal
TZ = timezone.get_current_timezone()


def at(d, hh, mm):
    return timezone.make_aware(datetime.combine(d, time(hh, mm)), TZ)


def login(username, role=None, superuser=False):
    u = (User.objects.create_superuser(username, "", "pw") if superuser
         else User.objects.create_user(username, password="pw", is_staff=True, first_name=username))
    if role:
        u.groups.add(Group.objects.get(name=role))
    c = Client()
    c.force_login(u)
    return u, c


class PayrollTests(TestCase):
    def setUp(self):
        self.emp, self.emp_c = login("ahmed")
        self.mgr, self.mgr_c = login("mgr", ROLE_ACCOUNTS_MANAGER)
        self.p = EmployeeProfile.objects.create(user=self.emp, monthly_salary=D("6000"), shift_start=time(10),
                                                shift_end=time(18), grace_minutes=15, off_days="4",
                                                start_date=date(2026, 1, 1))
        # أكتوبر 2026: الخميس 1 لحد السبت 31، الجمعة إجازة
        self.period = "2026-10"

    def punch(self, d, h_in, m_in, h_out, m_out):
        Attendance.objects.create(user=self.emp, kind="in", at=at(d, h_in, m_in), latitude=0, longitude=0, inside=True)
        Attendance.objects.create(user=self.emp, kind="out", at=at(d, h_out, m_out), latitude=0, longitude=0, inside=True)

    def test_month_calculation(self):
        d = date(2026, 10, 1)
        while d.month == 10:
            if d.weekday() != 4:
                self.punch(d, 10, 0, 18, 0)
            d += timedelta(days=1)
        # يوم 3 تأخير 45 دقيقة (30 بعد السماح)، يوم 4 غياب، يوم 5 إجازة متوافق عليها، يوم 6 أوفر تايم ساعة
        Attendance.objects.filter(at__date=date(2026, 10, 3), kind="in").update(at=at(date(2026, 10, 3), 10, 45))
        Attendance.objects.filter(at__date=date(2026, 10, 4)).delete()
        Attendance.objects.filter(at__date=date(2026, 10, 5)).delete()
        LeaveRequest.objects.create(user=self.emp, kind="annual", start_date=date(2026, 10, 5),
                                    end_date=date(2026, 10, 5), status="approved")
        Attendance.objects.filter(at__date=date(2026, 10, 6), kind="out").update(at=at(date(2026, 10, 6), 19, 0))
        st = month_stats(self.p, self.period, today=date(2026, 11, 1))
        self.assertEqual((st["work_days"], st["absent"], st["paid_leave"]), (26, 1, 1))
        self.assertEqual((st["late_minutes"], st["overtime"]), (30, 30))   # الأوفر تايم بعد الانصراف بنص ساعة
        self.assertEqual(st["absence_deduction"], D("400.00"))            # الغياب = أجر يومين (6000/30 × 2)
        self.assertEqual(st["late_deduction"], D("50.00"))                # تأخير 45 دقيقة = ربع يوم
        self.assertEqual(st["overtime_pay"], D("25.00"))                  # 30 دقيقة × 200/480 × 2
        self.assertEqual(st["net"], D("5575.00"))

        n = approve_payroll(self.period, self.mgr, today=date(2026, 11, 1))
        self.assertEqual(n, 1)
        self.assertEqual(approve_payroll(self.period, self.mgr, today=date(2026, 11, 1)), 0)  # مرة واحدة
        self.assertTrue(Expense.objects.filter(amount=D("5575.00")).exists())
        self.assertEqual(balance(self.emp), D("5575.00"))

    def test_days_before_start_date_are_not_absent(self):
        self.p.start_date = date(2026, 10, 20)
        self.p.save()
        st = month_stats(self.p, self.period, today=date(2026, 10, 22))
        self.assertEqual((st["work_days"], st["absent"]), (3, 2))   # 20 و 21 غياب، و22 لسه

    def test_permission_leave_excuses_lateness(self):
        d = date(2026, 10, 3)
        self.punch(d, 11, 15, 18, 0)   # 75 دقيقة − 15 سماح = 60
        LeaveRequest.objects.create(user=self.emp, kind="permission", start_date=d, end_date=d,
                                    hours=D("1"), status="approved")
        st = month_stats(self.p, self.period, today=date(2026, 10, 4))
        self.assertEqual(st["late_minutes"], 0)

    def test_statement_advance_and_pages(self):
        box = CashBox.objects.get(name="كاش المحل")
        r = self.mgr_c.post(reverse("employee_txn_add", args=[self.emp.pk]),
                            {"kind": "advance", "amount": "500", "box": box.pk, "date": "2026-10-20"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(balance(self.emp), D("-500"))
        self.assertEqual(CashEntry.objects.get(kind="salary").amount, D("-500"))
        self.assertEqual(self.emp_c.get(reverse("my_statement")).status_code, 302)
        self.assertContains(self.emp_c.get(reverse("employee_detail", args=[self.emp.pk])), "سلفة")
        self.assertEqual(self.emp_c.get(reverse("employee_detail", args=[self.mgr.pk])).status_code, 403)
        self.assertEqual(self.emp_c.post(reverse("employee_txn_add", args=[self.emp.pk]),
                                         {"kind": "bonus", "amount": "9"}).status_code, 403)
        for fmt in ("pdf", "xlsx"):
            self.assertEqual(self.emp_c.get(reverse("employee_statement_file", args=[self.emp.pk, fmt])).status_code, 200)
        self.assertContains(self.mgr_c.get(reverse("payroll") + "?month=2026-10"), "ahmed")
        self.assertEqual(self.mgr_c.get(reverse("employees")).status_code, 200)

    def test_leave_flow(self):
        self.emp_c.post(reverse("leave_request"), {"kind": "sick", "start_date": "2026-10-10", "end_date": "2026-10-11"})
        lv = LeaveRequest.objects.get()
        self.assertEqual((lv.status, lv.days), ("pending", 2))
        self.emp_c.post(reverse("leave_review", args=[lv.pk]), {"decision": "approve"})   # طلبه هو
        lv.refresh_from_db()
        self.assertEqual(lv.status, "pending")
        _o, other_c = login("other")
        self.assertEqual(other_c.post(reverse("leave_review", args=[lv.pk]), {"decision": "approve"}).status_code, 403)
        self.assertContains(self.mgr_c.get(reverse("leaves")), "إجازة مرضي")
        self.mgr_c.post(reverse("leave_review", args=[lv.pk]), {"decision": "approve"})
        lv.refresh_from_db()
        self.assertEqual((lv.status, lv.reviewed_by), ("approved", self.mgr))


class DirectManagerLeaveTests(TestCase):
    def test_direct_manager_approves_team_leave(self):
        emp, emp_c = login("worker")
        boss, boss_c = login("supervisor")          # مالوش صلاحية عامة، بس هو المدير المباشر
        EmployeeProfile.objects.create(user=emp, monthly_salary=D("5000"), manager=boss)
        emp_c.post(reverse("leave_request"), {"kind": "annual",
                                              "start_date": (timezone.localdate() + timedelta(days=5)).isoformat()})
        lv = LeaveRequest.objects.get()
        page = boss_c.get(reverse("leaves")).content.decode()
        self.assertIn("worker", page)
        from trade.pending import pending_items
        self.assertEqual([i["count"] for i in pending_items(boss) if i["key"] == "leaves"], [1])
        boss_c.post(reverse("leave_review", args=[lv.pk]), {"decision": "approve"})
        lv.refresh_from_db()
        self.assertEqual((lv.status, lv.reviewed_by), ("approved", boss))


class MissionTests(TestCase):
    def test_mission_flow(self):
        emp, c = login("driver")
        geo = {"lat": "30.0444", "lng": "31.2357", "accuracy": "15"}
        today = timezone.localdate().isoformat()
        # الطلب: التاريخ، النوع، المكان، من/إلى الساعة
        c.post(reverse("mission_request"), {"date": today, "kind": "external", "place": "محل النجمة",
                                            "from": "11:00", "to": "10:00", "purpose": "تحصيل"})
        self.assertFalse(Mission.objects.exists())                        # "إلى" قبل "من"
        c.post(reverse("mission_request"), {"date": today, "kind": "external", "place": "محل النجمة",
                                            "from": "10:00", "to": "12:00", "purpose": "تحصيل من محل النجمة"})
        m = Mission.objects.get()
        self.assertEqual((m.status, m.approval, m.get_kind_display()), ("planned", "pending", "خارجية"))
        # قبل الموافقة مينفعش يبدأ
        c.post(reverse("mission_start"), {"mission": m.pk, **geo})
        m.refresh_from_db()
        self.assertEqual(m.status, "planned")
        self.assertEqual(c.get(reverse("mission_approvals")).status_code, 403)
        mgr, mc = login("m2", ROLE_ACCOUNTS_MANAGER)
        self.assertContains(mc.get(reverse("mission_approvals")), "محل النجمة")
        from trade.pending import pending_items
        self.assertEqual([i["count"] for i in pending_items(mgr) if i["key"] == "mission_approvals"], [1])
        mc.post(reverse("mission_approvals"), {"mission": m.pk, "decision": "approve"})
        m.refresh_from_db()
        self.assertEqual((m.approval, m.decided_by), ("approved", mgr))
        c.post(reverse("mission_start"), {"mission": m.pk, **geo})
        m.refresh_from_db()
        self.assertEqual((m.status, m.points.count()), ("open", 1))
        c.post(reverse("mission_point", args=[m.pk]), {"kind": "arrive", "note": "محل النجمة", **geo, "lat": "30.05"})
        c.post(reverse("mission_point", args=[m.pk]), {"kind": "end", **geo})
        m.refresh_from_db()
        self.assertEqual((m.status, m.points.count()), ("done", 3))
        self.assertIn("google.com/maps/dir/", m.route_url)
        self.assertTrue(ActivityLog.objects.filter(text__contains="خلّص مأمورية").exists())
        self.assertEqual(c.get(reverse("missions_report")).status_code, 403)
        self.assertContains(mc.get(reverse("missions_report")), "تحصيل من محل النجمة")

    def test_employee_workplace_is_used_for_punch_distance(self):
        from trade.attendance import nearest_workplace
        from trade.models import Workplace
        office = Workplace.objects.create(name="المكتب", latitude=D("30.000000"), longitude=D("31.000000"))
        shop = Workplace.objects.create(name="المحل", latitude=D("30.100000"), longitude=D("31.100000"))
        emp, _c = login("karim")
        self.assertEqual(nearest_workplace(D("30.1"), D("31.1"), emp)[0], shop)       # من غير مكان محدد: الأقرب
        EmployeeProfile.objects.create(user=emp, workplace=office)
        w, dist = nearest_workplace(D("30.1"), D("31.1"), emp)
        self.assertEqual(w, office)                                                  # مكانه هو بس
        self.assertGreater(dist, 1000)


class StockAndReorderTests(TestCase):
    def setUp(self):
        self.boss, self.c = login("boss", superuser=True)
        self.sup = Supplier.objects.create(name="مورد")
        m = ClothingModel.objects.create(name="تيشرت", code="T1", low_stock_level=3)
        self.v = Variant.objects.create(model=m, size="M", sale_price=D("100"))
        pi = PurchaseInvoice.objects.create(supplier=self.sup, date=timezone.localdate())
        PurchaseItem.objects.create(invoice=pi, variant=self.v, quantity=12, unit_cost=D("50"))
        pi.confirm()

    def test_stock_count_apply(self):
        self.c.post(reverse("stock_counts"), {"name": "جرد"})
        sc = StockCount.objects.get()
        import json
        r = self.c.post(reverse("stock_count_set", args=[sc.pk]), json.dumps({"variant": self.v.pk, "counted": 10}),
                        content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.c.post(reverse("stock_count_action", args=[sc.pk]), {"action": "apply"})
        sc.refresh_from_db()
        self.v.refresh_from_db()
        self.assertEqual((sc.status, self.v.quantity), ("applied", 10))
        line = sc.lines.get()
        self.assertEqual((line.expected, line.counted), (12, 10))
        self.assertContains(self.c.get(reverse("stock_count_detail", args=[sc.pk])), "-2")

    def test_reorder_and_draft_invoice(self):
        seller = Seller.objects.get(name="خالد فلكس")
        inv = SaleInvoice.objects.create(seller=seller)
        SaleItem.objects.create(invoice=inv, variant=self.v, quantity=10, unit_price=D("100"))
        inv.confirm()   # فضل 2، اتباع 10 في الشهر
        page = self.c.get(reverse("reorder")).content.decode()
        self.assertIn("مورد", page)
        self.c.post(reverse("reorder_create"), {"supplier": self.sup.pk, "days": 30, "cover": 30})
        draft = PurchaseInvoice.objects.filter(is_confirmed=False).get()
        self.assertEqual(draft.items.get().quantity, 11)   # 10 + 3 حد − 2 موجود
        self.assertEqual(self.c.get(reverse("reorder") + "?export=xlsx").status_code, 200)


class NightlyAndOnlineTests(TestCase):
    def test_nightly_summary_and_backup(self):
        out = io.StringIO()
        call_command("nightly", "--dry-run", stdout=out)
        self.assertIn("ملخص يوم", out.getvalue())
        with mock.patch("trade.management.commands.backup_db.make_backup") as mb, \
                mock.patch("trade.management.commands.nightly.config",
                           return_value={"TOKEN": "t", "BACKUP_CHAT_ID": "1", "CHAT_ID": "", "FEED_KEY": "",
                                         "ACCOUNTANT_CHAT_ID": ""}), \
                mock.patch("trade.management.commands.nightly.send_document", return_value=(True, "")) as sd:
            mb.return_value = mock.Mock(stat=lambda: mock.Mock(st_size=2048), __str__=lambda s: "/tmp/b.tar.gz")
            call_command("nightly", stdout=io.StringIO())
            self.assertTrue(sd.called)
        self.assertTrue(ActivityLog.objects.filter(text__contains="واتبعتت لتليجرام").exists())

    def test_online_profit_on_collection_day(self):
        seller = Seller.objects.get(name="خالد فلكس")
        m = ClothingModel.objects.create(name="ت", code="X")
        v = Variant.objects.create(model=m, size="M", sale_price=D("100"), quantity=5, avg_cost=D("40"))
        o = OnlineOrder.create_order(customer_name="ع", phone="010", items=[{"id": v.pk, "qty": 1, "price": 100}],
                                     seller=seller)
        o.set_status(OnlineOrder.SHIPPED)
        o.set_status(OnlineOrder.COLLECTED, box=CashBox.objects.get(name="شركة الشحن"))
        o.refresh_from_db()
        self.assertIsNotNone(o.status_at)
        old = o.status_at
        o.notes = "تعديل بعدين"
        o.save()
        o.refresh_from_db()
        self.assertEqual(o.status_at, old)   # التعديل ما بيغيّرش يوم الربح


class OvernightWorkDayTests(PayrollTests):
    """يوم الشغل من 7:01 الصبح لحد 7:00 الصبح اللي بعده: اللي بيبات انصرافه بيتحسب على يوم حضوره"""

    def test_work_day_boundary(self):
        from trade.attendance import work_day
        d = date(2026, 10, 1)
        self.assertEqual(work_day(at(d, 7, 0)), d - timedelta(days=1))   # 7:00 = آخر اليوم اللي فات
        self.assertEqual(work_day(at(d, 7, 1)), d)                       # 7:01 = بداية يوم جديد
        self.assertEqual(work_day(at(d + timedelta(days=1), 3, 0)), d)   # 3 الفجر = نفس يوم الحضور

    def test_overnight_checkout_is_same_day_and_overtime(self):
        from unittest import mock
        from trade.attendance import next_kind
        d = date(2026, 10, 1)
        Attendance.objects.create(user=self.emp, kind="in", at=at(d, 10, 0), latitude=0, longitude=0, inside=True)
        with mock.patch("django.utils.timezone.now", return_value=at(d + timedelta(days=1), 3, 0)):
            self.assertEqual(next_kind(self.emp), "out")                 # 3 الفجر: انصراف مش حضور جديد
        with mock.patch("django.utils.timezone.now", return_value=at(d + timedelta(days=1), 7, 30)):
            self.assertEqual(next_kind(self.emp), "in")                  # 7:30 يوم جديد: حضور
        Attendance.objects.create(user=self.emp, kind="out", at=at(d + timedelta(days=1), 3, 0),
                                  latitude=0, longitude=0, inside=True)
        st = month_stats(self.p, self.period, today=date(2026, 11, 1))
        row = next(r for r in st["days"] if r["date"] == d)
        self.assertEqual((row["status"], row["early"], row["overtime"]), ("حضور", 0, 9 * 60 - 30))   # 18:30 ← 3:00
        nxt = next(r for r in st["days"] if r["date"] == d + timedelta(days=2))   # 2 أكتوبر جمعة إجازة
        self.assertEqual(nxt["status"], "غياب")                          # الانصراف ماعملش يوم حضور تاني


class LeaveReportEditTests(TestCase):
    def setUp(self):
        self.emp, self.emp_c = login("ahmed")
        self.mgr, self.mgr_c = login("mgr", ROLE_ACCOUNTS_MANAGER)

    def test_report_and_edit(self):
        lv = LeaveRequest.objects.create(user=self.emp, kind="annual", start_date=date(2026, 10, 5),
                                         end_date=date(2026, 10, 7), status="approved")
        LeaveRequest.objects.create(user=self.emp, kind="permission", start_date=date(2026, 10, 9),
                                    end_date=date(2026, 10, 9), hours=D("2"), status="pending")
        url = reverse("leave_report")
        self.assertEqual(self.emp_c.get(url).status_code, 403)                      # الموظف مالوش التقرير
        page = self.mgr_c.get(url, {"from": "2026-10-01", "to": "2026-10-31"}).content.decode()
        for t in ("إجازة سنوية", "3 يوم", "2 ساعة", "مستني الموافقة"):
            self.assertIn(t, page)
        x = self.mgr_c.get(url, {"from": "2026-10-01", "to": "2026-10-31", "format": "xlsx"})
        self.assertTrue(x["Content-Type"].startswith("application/vnd.openxmlformats"))
        r = self.mgr_c.post(reverse("leave_edit", args=[lv.pk]), {
            "kind": "monthly", "status": "approved", "start_date": "2026-10-05", "end_date": "2026-10-06",
            "reason": "ظروف", "review_note": "اتعدلت"})
        self.assertEqual(r.status_code, 302)
        lv.refresh_from_db()
        self.assertEqual((lv.kind, lv.days, lv.reason), ("monthly", 2, "ظروف"))
        self.assertEqual(self.emp_c.post(reverse("leave_edit", args=[lv.pk]), {"delete": "1"}).status_code, 403)
        self.mgr_c.post(reverse("leave_edit", args=[lv.pk]), {"delete": "1"})
        self.assertFalse(LeaveRequest.objects.filter(pk=lv.pk).exists())


class WorkPolicyTests(PayrollTests):
    """لائحة الشغل: شرايح التأخير، إذن ربع ساعة × 4، الأوفر تايم قبل وبعد، بدل الإجازة، الإجازات والسلف"""

    test_month_calculation = None        # اختبار الوردية القديمة (10 لـ 6) مش للائحة دي

    def setUp(self):
        super().setUp()
        self.p.shift_start, self.p.shift_end, self.p.off_days = time(15), time(0), ""
        self.p.save()

    def test_late_tiers_and_permits(self):
        from trade.payroll import late_fraction
        self.assertEqual([late_fraction(m, 15) for m in (15, 16, 60, 61, 120, 121)],
                         [D("0"), D("0.25"), D("0.25"), D("0.5"), D("0.5"), D("1")])
        for day, m in ((1, 25), (2, 20), (3, 30), (4, 18), (5, 22)):    # 5 أيام تأخير ربع ساعة بعد السماح
            self.punch(date(2026, 10, day), 15, m, 23, 59)
        Attendance.objects.filter(kind="out").update(at=F("at") + timedelta(minutes=1))   # 12 بالليل بالظبط
        st = month_stats(self.p, self.period, today=date(2026, 10, 6))
        self.assertEqual((st["permits"], st["late_days"]), (4, D("0.25")))   # 4 أذونات، والخامس ربع يوم

    def test_overtime_windows_double(self):
        d = date(2026, 10, 1)
        self.punch(d, 12, 0, 23, 0)
        Attendance.objects.filter(kind="out").update(at=at(d + timedelta(days=1), 2, 30))
        st = month_stats(self.p, self.period, today=d + timedelta(days=1))
        self.assertEqual(st["overtime"], 150 + 120)        # 12:00 ← 2:30 الضهر + 12:30 ← 2:30 الفجر
        self.assertEqual(st["overtime_pay"], (D("200") / 540 * 270 * 2).quantize(D("0.01")))

    def test_absence_double_and_leave_allowance(self):
        self.p.start_date = date(2026, 9, 1)
        self.p.save()
        d = date(2026, 10, 1)
        while d.month == 10:
            if d.day not in (5, 6, 7):
                self.punch(d, 15, 0, 23, 59)
            d += timedelta(days=1)
        LeaveRequest.objects.create(user=self.emp, kind="monthly", start_date=date(2026, 10, 5),
                                    end_date=date(2026, 10, 5), status="approved")
        st = month_stats(self.p, self.period, today=date(2026, 11, 2))
        self.assertEqual((st["absent"], st["monthly_leave"], st["leave_allowance_days"]), (2, 1, 3))
        self.assertEqual(st["absence_deduction"], D("800.00"))
        self.assertEqual(st["leave_allowance"], D("1200.00"))

    def test_leave_rules_and_advance_rules(self):
        from trade.payroll import advance_error
        today = timezone.localdate()
        self.emp_c.post(reverse("leave_request"), {"kind": "monthly", "start_date": today.isoformat()})
        self.assertFalse(LeaveRequest.objects.exists())                # لازم قبلها بيومين
        self.emp_c.post(reverse("leave_request"), {"kind": "marriage", "start_date": "2027-03-01",
                                                   "end_date": "2027-03-10"})
        self.assertFalse(LeaveRequest.objects.exists())                # الزواج أقصاه 7
        self.emp_c.post(reverse("leave_request"), {"kind": "death", "start_date": today.isoformat(),
                                                   "end_date": (today + timedelta(days=1)).isoformat()})
        self.assertEqual(LeaveRequest.objects.get().kind, "death")
        self.assertIn("نص الشهر", advance_error(self.emp, D("100"), date(2026, 10, 10)))
        self.assertEqual(advance_error(self.emp, D("2000"), date(2026, 10, 16)), "")
        self.assertIn("تلت المرتب", advance_error(self.emp, D("2001"), date(2026, 10, 16)))
