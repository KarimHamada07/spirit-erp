# SPIRIT ERP

نظام Django 5.2 لمحل/مصنع ملابس (بيع، مخزون، خزينة، أونلاين، إنتاج). الواجهة عربي (RTL) فوق
django-jazzmin، والمستخدمين بيكتبوا بالعامية المصري — الرسايل والتعليقات في الكود بالعامية كمان.
بيترفع على PythonAnywhere (SQLite) — شوف `DEPLOY.md`.

## التشغيل والاختبارات
```bash
pip install -r requirements.txt
DJANGO_DEBUG=1 python manage.py migrate
DJANGO_DEBUG=1 python manage.py runserver
DJANGO_SECRET_KEY=x python manage.py test trade      # الاختبارات بإعدادات الإنتاج (من غير تحويل https)
```
- من غير `DJANGO_DEBUG=1` لازم `DJANGO_SECRET_KEY`، وإلا الإعدادات بترفض تشتغل.
- `settings.TESTING` بيلغي `SECURE_SSL_REDIRECT` وقت `manage.py test` بس.

## خريطة الكود (`trade/`)
- `models.py` — كل الموديلات. القواعد المهمة جوه الموديل نفسه: `confirm()` للفواتير والمرتجعات
  ومشتريات الخامات، `ProductionOrder.complete()`، `OnlineOrder.set_status()`. كلها `transaction.atomic`
  وبتستخدم `select_for_update` على المخزون.
- المخزون: `Variant.quantity` و `avg_cost` (متوسط مرجّح عن طريق `add_stock`) — مش editable، بيتغيروا بس
  من العمليات. نفس الفكرة في `RawMaterial`.
- `treasury.py` — كل حركة فلوس بتعدي من هنا وبتتسجل `CashEntry` (موجب داخل / سالب خارج).
- مديونية العميل: `Customer.objects.with_balance()` (subqueries). المرتجع على الحساب بيتخصم بـ
  `SaleReturnItem.unit_refund` (سعر البيع بعد نصيبه من خصم الفاتورة، بيتثبت وقت التأكيد).
- رصيد المورد (`Supplier.balance`) بالإشارة: موجب = ليه عندنا، سالب = لينا عنده (دفعة مقدمة تحت الحساب).
  `SupplierPayment.kind`: `pay` (سداد، ينفع أكتر من المستحق) أو `refund` (استرداد، مش أكتر من اللي لينا).
- التكويد: `coding_views.py` (عميل/مورد/صنف). العميل: محل، موبايلات (`phone` + `other_phones`)، محافظة ومنطقة،
  `customer_type` (نقدي/آجل/دفعات)، `credit_limit`. المورد: نوع وتصنيفات (`categories` أكواد + other).
  الصنف: مقاسات السيري × الألوان بتعمل الـ Variants، و`series_size` = عدد المقاسات. أسعار البيع بتيجي من
  `PurchaseItem.sale_price/wholesale_price` وقت تأكيد فاتورة التوريد (والصنف اللي سعره صفر لازم يتحددله سعر).
- `debts.py` + `debt_views.py` — أعمار المديونيات (FIFO) ومتابعة التحصيل للمحاسب (`DebtFollowUp`).
- `profit.py` (تقرير الربحية)، `analytics_views.py` (رسوم)، `report_views.py` (تقارير + Excel).
- `notify.py` — `log_event(text, audience="")` بيسجل `ActivityLog` وبيبعته تليجرام (مباشر أو عن طريق
  الناقل الخارجي اللي بيسحب `/activity/feed/`). `audience="accountant"` بيروح لشات المحاسب. `photo=` (صورة البصمة في
  private_media) بتتبعت `sendPhoto` في الإرسال المباشر، وللناقل `photo_url` = رابط موقّع 7 أيام (`activity_photo`).
- `signals.py` — أحداث تليجرام (تأكيد فواتير، دفعات، مخزون منخفض حسب `ClothingModel.low_stock_level`).
- `audit.py` — سجل المراجعة (قبل/بعد ومين عملها باليوزر) للموديلات في `TRACKED`؛ `AUDIT_ONLY` بيتسجلوا من غير
  رسالة تليجرام إضافية. أي موديل جديد مهم ضيفه هنا. أكشن التأكيد في لوحة الإدارة لازم `allowed_permissions = ("change",)`.
- `roles.py` — مصفوفة صلاحيات الأدوار (مجموعات Django بتتحدث بعد كل migrate، `permissions.set` = بالظبط). أي موديل جديد لازم
  صلاحياته تتضاف هنا للدور المناسب. التقارير والتحليلات والربحية (ولوحة الفلوس في الداشبورد) بصلاحية `view_reports`
  (مدير الحسابات بس). السيلز من غير الخزينة/الخزن/الموردين/البائعين/المخازن (الخزن اختيارات في البيع والتحصيل بس)،
  والمحاسب من غير الموظفين والحضور والمأموريات، والمخزن من غير التوريد والإنتاج. اقتراحات الطلب = `view_stockcount`.
- `middleware.py` — بيحقن الثيم (CSS/JS) ووسوم الـ PWA في صفحات القالب، وبيبدّل قايمة Jazzmin بقايمتنا.
- `menu.py` — القايمة الجانبية المقسمة (البيع، العملاء، المخزون...) وشريط الموبايل اللي تحت. أي صفحة جديدة
  تتضاف في `MENU` بصلاحيتها (والصفحات اللي بتتفتح قليل في `MORE` تحت "صفحات أكتر"). `QUICK` = زرار "+" العائم
  على الموبايل. التثبيت (النجمة) في `ui.js` ومتخزن في localStorage.
- `pending.py` — الحاجات المستنية حد يتصرف فيها حسب الصلاحية (إجازات، تصفية عهد، متابعة تحصيل، أونلاين،
  توريد، جرد): أرقام حمرا في القايمة + كارت "محتاج تتصرف فيه" في لوحة التحكم. المفتاح = target الصفحة في `MENU`.
- لوحة التحكم (`views.dashboard`) حسب الصلاحيات (`dashboard_sections`): الربح والمصروفات لـ `view_expense` بس،
  والبياع المربوط بحسابه (`Seller.user`) بيشوف مبيعاته وعمولته، ونقطة البيع بتختاره لوحدها.
- `quick_views.py` — فورم التحصيل السريع والمصروف (بدل لوحة الإدارة). منطق التحصيل في `customer_views.take_payment`.
  كشف حساب العميل ليه رابط موقّع `/s/<token>/` (30 يوم) بيتبعت واتساب من صفحة العميل.
- الموقع (المتجر) على `spiritegy.org`: نفس المشروع ونفس القاعدة. `store_views.StoreHostMiddleware` بيخلي أي
  دومين في `settings.STORE_HOSTS` يستخدم `config/store_urls.py` (المتجر بس). على دومين السيستم المتجر للمعاينة على
  `/shop/` (namespace `store`). القوالب في `templates/trade/store/` (مش admin) والشكل `static/trade/store/store.css`.
  الطلب `WebOrder` محتاج تأكيد من `store_admin_views` (طلبات الموقع) ← `WebOrder.confirm()` بيعمل `OnlineOrder`
  ويخصم المخزون. الموديل بيظهر لو `show_online` وليه مخزون. الصور `ProductImage` بتتصغر وقت الرفع (`store_media.py`)
  وبتتحفظ في `MEDIA_ROOT` (`media/`). مصاريف الشحن `ShippingZone`، والإعدادات `StoreSettings.get()`.
  في الاختبارات استخدم `reverse(..., urlconf="config.store_urls")` مع `HTTP_HOST="spiritegy.org"`.
  الشكل داكن مودرن بحركة: `static/trade/store/store.js` (ظهور العناصر `.rv`، سلايدر `HeroSlide`، سلة جانبية
  بـ fetch على `cart_add` مع هيدر `X-Requested-With: fetch` و`cart_drawer`، معاينة سريعة `quick`، المفضلة وآخر
  المشاهدات في localStorage وبيتعرضوا من `cards?codes=`). دليل المقاسات من `StoreSettings.size_guide`.
- `help_texts.py` — شرح كل صفحة (`PAGE_HELP` بالـ url name، و`MODEL_HELP` لجداول لوحة الإدارة) بيظهر في صندوق
  "الصفحة دي بتعمل إيه؟"، و`MENU_TIPS` تلميحات القايمة. أي صفحة أو جدول جديد لازم يتضافله شرح (فيه اختبار).
- `static/trade/js/ui.js` + `static/trade/css/ui.css` — التلميحات لكل زرار (data-tip ← title ← قاموس بالنص
  ← الأيقونة)، والحركات (ظهور، عدّاد الأرقام، ripple، شريط تحميل)، والشكل المودرن. بيتحمّلوا من الـ middleware
  برقم إصدار. لأي زرار جديد مهم: حط `data-tip="..."` بالشرح.
- `security.py` — قفل الدخول (5 غلط لنفس اليوزر/الجهاز أو 20 للجهاز = 15 دقيقة، `admin.site.login_form`)، و`safe_back`
  للرجوع بالـ Referer (نفس الموقع بس)، و`hit()` لتحديد عدد الطلبات من الموقع. الكاش ملفات في `cache/`.
  كل صفحة فيها بيانات لازم `has_perm` (مش `staff_member_required` لوحده، لأن كل الموظفين staff عشان البصمة).
- `pwa_views.py` — manifest و service worker (الصفحات دايماً من السيرفر؛ الكاش للملفات الثابتة بس).
- `statements.py` — كشوف حساب العملاء والموردين (PDF و Excel، بفترة). الرصيد الافتتاحي
  `opening_balance` على العميل والمورد داخل في الأرصدة والكشوف وأعمار المديونيات.
- `data_io.py` + `data_views.py` — استيراد/تصدير Excel (فورم ← رفع ← معاينة ← تأكيد). كل نوع `Spec`؛
  الاستيراد ذري، وبيكتم رسايل تليجرام (`notify.muted`) ويبعت رسالة ملخص واحدة. محتاج صلاحية
  `trade.import_data`. حساب مورد قديم بالتفصيل: `history_import.py` + `data_views.supplier_history` (البضاعة بس: فاتورة توريد لكل يوم
  متعلّمة مؤكدة من غير `confirm()`، والكمية بتدخل المخزن بـ `add_stock` بسعر الشراء على مقاس "مجمّع" و`unit_cost` = آخر سعر؛
  الدفعات: علامة "سجّل الدفعات" (`with_payments`) بتسجلها على الحساب من غير `CashEntry` (المورد على خزنة "دفعات قبل السيستم" المقفولة،
  والعميل `Payment` من غير خزنة وnotes بتخلص بـ `HISTORY_TAG`)، وإلا بتنزل من شيت حركة الخزنة. `remove_history` بيمسح اللي اتسجل ولو دخل المخزن بيطلّعه). وبنفس الشكل حساب عميل قديم
  (`customer_history` / `apply_customer`): فاتورة بيع آجل جملة لكل يوم، متعلّمة مؤكدة من غير `confirm()`، والكمية بتخرج من المخزن
  (ممكن بالسالب لحد الجرد) و`unit_cost` = `cost_basis`؛ `remove_customer_history` بيرجّع البضاعة.
  فواتير بيع Excel لعميل متكوّد (`data_views.invoice_import` + `history_import.parse_invoices/apply_invoices`): شيت لكل فاتورة
  (`Invoice No.`/`Date` فوق، `CODE|Discription|color|Qty|Price`، الخصم نسبة أو مبلغ تحت)، كذا ملف مرة واحدة، كلها على العميل المختار
  آجل بخصمها، والبضاعة بتخرج من المخزن على مقاس "مجمّع" باللون؛ نفس الرقم لنفس العميل مابيتكررش (`INVOICE_TAG` في notes).
- العهدة: `custody_views.py`. العهدة العامة (`custody_summary`) = المقبوضات − المصروفات − اللي اتسلّم.
  التسليم بيتسجل على `CustodyHolder` (موظف بيتختار بحسابه، أو اسم بيتكتب من بره؛ `resolve_holder`
  بيعمله لوحده أول مرة)، ورصيده = اللي استلمه − تصفيات
  `CustodyClearance` المعتمدة. التصفية بتتطلب من المحاسب أو صاحب العهدة نفسه، وبتتحسب بس بموافقة
  `trade.approve_custodyclearance` (المحاسب ومدير الحسابات، ومحدش يوافق على طلبه)، والصرف المعتمد بيعمل `Expense` مربوط بيها.
- البصمة: `attendance.py` + `attendance_views.py`. صورة لايف من الكاميرا (getUserMedia، مفيش رفع ملف)
  مع كود مؤقت في الـ session (مرة واحدة، 3 دقايق)، والسيرفر بيتأكد من وجود وش بـ OpenCV
  (`opencv-python-headless`)، واللوكيشن بيتقارن بأماكن الشغل `Workplace`. الموظف اللي مالوش صلاحية
  `view_saleinvoice` بيتحوّل من لوحة التحكم لـ "بصمتي". التقرير بصلاحية `view_attendance`.
  **يوم الشغل من 7:01 الصبح لحد 7:00 الصبح اللي بعده** (اللي بيبات انصرافه على يوم حضوره): `attendance.work_day(dt)`،
  `current_work_day()`، `day_filter(d1, d2)` — استخدمهم بدل `at__date` في أي تجميع للبصمات (البصمة، التقرير، المرتب، nightly).
- الموظفين: `payroll.py` (المرتب من البصمة والإجازات: اليوم = المرتب ÷ 30، والتأخير/الأوفر تايم بالدقيقة) +
  `employee_views.py` (كشف حساب `EmployeeTxn`، الإجازات `LeaveRequest` بموافقة المدير المباشر `EmployeeProfile.manager` أو
  `approve_leaverequest`؛ `employee_views.leave_approver_qs`). اعتماد المرتبات `add_employeetxn` (مدير الحسابات/الأدمن).
  `EmployeeProfile.start_date`: اللي قبله مش غياب.
  **لائحة الشغل** (ثوابت أول `payroll.py`): الوردية الافتراضية 3 العصر لـ 12 بالليل، التأخير شرايح (`late_fraction`: بعد السماح لحد ساعة
  ربع يوم، لحد ساعتين نص يوم، أكتر يوم)، إذن ربع ساعة × 4 في الشهر (`PERMITS`)، الغياب = أجر يومين، الأوفر تايم ×`overtime_rate` (2)
  بعد الانصراف بنص ساعة لحد 7 الصبح وقبل الحضور (3 ساعات لحد نص ساعة)، بدل الإجازة الشهرية = أجر يومين لكل يوم ما اتاخدش
  (للشهر اللي خلص ولو `off_days` فاضي). الإجازات: وفاة 2 وزواج 7 مدفوعين، والشهرية/السنوية بطلب قبلها بيومين. السلفة
  (`advance_error`) من يوم 16 وفي حدود تلت المرتب، وبتتطرح في المرتبات (`to_pay`). تطبيقها على الموظفين: `apply_work_policy [--yes]`.
- المأموريات: `mission_views.py` (بداية/وصول/نهاية باللوكيشن، وخط السير على خريطة جوجل).
- فاتورة التوريد في لوحة الإدارة: بنودها بالكود زي المرتجعات (`return_admin.PurchaseItemForm`، `ItemRows({noLimit: true})` من غير
  حد للكمية، وسعر الشراء الفاضي = تكلفة الصنف). اسم الصنف `Variant.__str__` بيبدأ بالكود.
  استلام المخزن "على العمى": `dispatch_views.purchase_receipts` (صلاحية `receive_purchase`، مدير المخزن) بيكتب العدد من غير ما يشوف
  الكمية ← `PurchaseItem.received_qty`؛ مطابق = `confirm()` و`receipt_status="ok"`، فرق = `"diff"` + رسالة للمحاسب بالتفاصيل.
- المرتجعات في لوحة الإدارة: `return_admin.py` (بنود بكود الصنف زي فاتورة البيع وبـ `static/trade/js/item_rows.js`؛ مرتجع المورد
  بسعر التكلفة، ومرتجع العميل: تختار العميل ← فواتيره، والسعر من الفاتورة بعد نصيبه من الخصم). طباعة مرتجع المورد
  `supplier_views.purchase_return_print`. الكشوف بالأعمدة `statements.statement_table` (PDF/Excel/الشاشة).
- المأموريات: طلب (تاريخ/نوع/مكان/من-إلى) ← موافقة `approve_mission` (`mission_approvals`) ← بداية وتتبع. مكان بصمة الموظف
  `EmployeeProfile.workplace` (لو متحدد البصمة بتتقاس عليه بس)، وأماكن الشغل بتتضاف "من مكاني الحالي".
- المخازن (`Warehouse`: رئيسي/ستوك المحل/مصنع/قماش): رصيد الرئيسي = `Variant.quantity` − أرصدة باقي المخازن (`StockLevel`)،
  فأي حركة قديمة (توريد من غير مخزن، أونلاين، جرد، مرتجعات) بتمشي على الرئيسي. `level_map`/`shop_available`/`shop_reserved`.
  إذن الصرف `StockTransfer.send()` بينقل الرصيد (لوحة الإدارة للإضافة، و`dispatch_views` للقايمة والطباعة و✓ استلمت).
  فاتورة التوريد ليها `warehouse`. فاتورة البيع `source`: `stock` (من ستوك المحل، بتتأكد على طول) أو `warehouse`
  (`fulfillment.py`: طلب صرف ← المخزن يجهّز في `prep_requests` ← الكمية تتنقل للستوك محجوزة للفاتورة ← السيلز
  "جاري التسليم"/"تم التسليم" في `deliveries` ← `confirm()` + الفلوس). فاضي = الرئيسي (القديم).
  مرتجع العميل في لوحة الإدارة بينبّه لو فاتورة البيع عليها خصم (`admin.invoice_discount_note`).
- طرق الدفع: فاتورة البيع في لوحة الإدارة `pay_method` فيها "شحن بمقابل" (`shipping`: العهدة = خزنة شركة الشحن، والسطر في
  `payment_plan` عليه `shipping: true`؛ زرار "تم التحصيل" = `customer_views.sale_shipping_collect` ← `treasury.collect_shipping`
  تحويل مربوط بالفاتورة لخزنة بتتختار، والإلغاء بيعكس التحويل) و"أكتر من طريقة" (`split`: خانة مخفية `pay_split` JSON من
  `static/trade/js/pay_split.js`، والباقي آجل على العميل لو مش نقدي). فاتورة التوريد `PurchaseInvoice.payment_plan` (نفس الجدول،
  فاضي = على الحساب) بتتسجل `record_supplier_payment` جوه `confirm()`. البائع في فاتورة البيع = بائع العميل، ومدير الحسابات
  (`change_customer_seller`) يقدر يغيّره. التكويد فيه بحث `coding_views.search_parties` (اسم/موبايل/كود = رقم العميل/المورد).
- مرتجع العميل في لوحة الإدارة: الفاتورة الأصلية والخصم اختياري (`return_admin.SaleReturnForm`)؛ من غير فاتورة الأصناف بتيجي من كل
  فواتير العميل (`sale_return_data()["customers"]`، من غير حد أيام) و`SaleReturnFormSet._pick_invoice` بيختار أحدث فاتورة فيها كل
  البنود. رد الفلوس بأكتر من طريقة (`refund_split` ← `SaleReturn.refund_plan` مسودة، و`confirm()` بيستخدمها والباقي من الحساب).
- الشيكات: خزنة نوعها `cheque` ("شيكات واردة (تحت التحصيل)" و"شيكات صادرة"). أي `CashEntry.post` على خزنة شيكات (إلا transfer/adjust)
  لازم `cheque={"no","date","bank"}` وبيعمل `Cheque` (وارد لو موجب، صادر لو سالب). البيانات من `treasury.cheque_from_post` (خانات
  `cheque_no/date/bank` في `_cheque_fields.html` وبتظهر من `ui.js` لما الخزنة data-method="cheque")، أو في سطور "أكتر من طريقة"
  (`treasury.split_plan`، `PaySplit({cheques})`)، أو `pay_method="cheque"` في فاتورة البيع. التقرير `cheque_views.cheques` (+ Excel،
  `view_cheque`)، "اتصرف" = `Cheque.clear(box)` تحويل، "مرتجع" = `bounce()` بيلغي الدفعة. تنبيه 5 أيام `treasury.cheque_alerts` من `nightly`.
- المصروف `Expense`: `name` و`box` (العهدة، بتتخصم بـ `CashEntry` kind `expense` مربوطة بيه وبتتحدث مع التعديل) و`description`.
  رصيد شركة الشحن والفواتير اللي ما اتحصّلتش `treasury.shipping_pending()` في الخزينة وتقفيل اليوم وملخص `nightly`.
- بيان القص: `CutSheet` (صنف × لون قماش، بنفس معادلات شيت الإكسل كـ properties: `piece_use` = وزن الفرشة ÷ `pieces_per_spread`،
  `waste_pct` افتراضي 2%، الفعلي من `actual_used`، و`unit_cost` = قماش القطعة الفعلي أو المتوقع + المصاريف) + `CutSheet.receive(series)`:
  الاستلام بالسيري ← مقاسات `ClothingModel.series_list` (بتتكرر) ← `add_stock` بالتكلفة + `StockLevel` للمخزن + `unit_cost` للصنف
  (`CutReceipt`). الصفحة `cut_views.cut_sheets` (+ Excel)، والإضافة/التعديل من لوحة الإدارة.
- الجرد واقتراحات الطلب: `stock_count_views.py` (`StockCount.apply` بصلاحية `apply_stockcount`). الجرد بيعرض كل الأصناف النشطة
  (اللي ليها رصيد الأول)، وخانة العدد نص بيقبل الأرقام العربي، والجرد الأعمى مالوش عمود فرق (ماتكتبش على آخر خانة في الصف).
  ورقة الجرد للطباعة `stock_count_print` (من غير رصيد السيستم، خانة فاضية للعدد + سطور فاضية، الافتراضي اللي ليها رصيد و`?all=1` للكل).
- تعديل كمية المخزن يدوي من "المقاسات والألوان" (`admin.VariantStockForm`، `set_quantity` + سبب إجباري، لـ `apply_stockcount`)
  وبيتسجل للمحاسب. فاتورة البيع: الصنف اللي مقاسه "مجمّع" ليه `SaleItem.manual_color` (لون باليد، إجباري) والكمية من رصيد المجمّع؛
  الطباعة بتستخدم `SaleItem.color_label`. نقطة البيع: إعادة الرسم بـ `setHTML` (من غير ما الصفحة تنط).
- تقرير الإجازات `employee_views.leave_report` (+ Excel) وتعديل/مسح أي طلب `leave_edit`، بصلاحية `approve_leaverequest`.
- المبيعات: `SaleInvoice.channel` (قطاعي/جملة/تسويق/أون لاين؛ الجملة بسعر الجملة والباقي قطاعي)، `delivery`،
  `payment_plan` (خزن + "account" = من الحساب، و`account_amount`). حد ائتمان العميل أو تاريخ غير النهارده (من غير
  `change_invoice_date`) = `approval="pending"` ومش بتتأكد غير من `sale_approvals` (`approve_saleinvoice`).
  المرتجع `pos_return`: بالعميل والصنف (FIFO على بنود البيع، مرتجع لكل فاتورة بنفس `group`) أو برقم الفاتورة،
  ورد الفلوس سطور خزن و/أو حساب (`SaleReturn.account_amount` هو اللي بيقلل المديونية). السيري للجملة بس
  (`ClothingModel.series_sizes`، المقاس ممكن يتكرر). كشف العميل فيه `summary` (فواتير/مرتجعات/دفعات).
- فاتورة البيع في لوحة الإدارة: `sale_admin.py` (البنود بكود الصنف ← الاسم/التصنيف لوحدهم، اللون والمقاس اختيار، الكمية
  مش أكتر من الرصيد، والسعر مش أقل من `price_for(channel)`؛ البائع من العميل؛ الربحية لـ `approve_saleinvoice` بس؛
  الجافاسكربت في `templates/admin/trade/saleinvoice/change_form.html`، والـ inline prefix = `items`).
  "نوع الفاتورة" (`pay_method`: نقدي/محفظة/إنستاباي/تحويل/آجل/تسوية) + "العهدة" (`pay_box` = خزنة من نفس النوع،
  مش بتظهر في الطباعة) بيتحفظوا في `payment_plan`؛ التسوية = `account` من رصيد العميل. أكشن `confirm_sales` بيخصم
  المخزن ويسجل الفلوس في الخزنة (`record_sale_payments`). العهد الافتراضية `treasury.CUSTODY_BOXES`.
- نقطة البيع: سعر الجملة `Variant.wholesale_price` حسب القناة، وتعديل السعر بصلاحية `change_sale_price` بس
  (السيرفر بيتحقق). المرتجع من نفس الشاشة برقم الفاتورة (`pos_return_lookup` / `pos_return`).
  الفاتورة ليها رابط موقّع للعميل `/i/<token>/` بيتبعت واتساب.
- الباركود: `barcodes.py`. كل `Variant.barcode` (فاضي = `20`+رقمه 6 خانات، أو باركود المصنع من تكويد الصنف)، وفاتورة
  البيع `31`+رقمها، وأوردر الأونلاين `32`+رقمه (أرقام بس عشان الكيبورد العربي). الملصقات `labels.py` + `barcode_views.barcode_labels`
  (من الموديل أو فاتورة التوريد). `ui.js` بيلقط الإسكانر بره الخانات ويبعت `erp-scan` (نقطة البيع بتمسكه: قطعة في القطاعي،
  سيري في الجملة) وإلا بيفتح `/scan/?c=`. الوسم `{% barcode %}` في `templatetags/barcode_tags.py`.
  ورق استيكر A4 على برنتر عادي `labels.SHEETS` (44 ملصق 48.5×25.4، بداية من ملصق رقم + زق بالمللي بيتفتكر في localStorage).
  بوالص الأونلاين `online_views.online_print` (3 في ورقة A4).
- الصنف مربوط بمورده `ClothingModel.supplier` (من تكويد الصنف، أو لوحده من أول فاتورة توريد تتأكد وشيت المصنع، واقتراحات
  الطلب بتستخدمه لو الصنف ما اتشراش قبل كده).
- تكلفة القطعة `ClothingModel.unit_cost` من تكويد الصنف: `Variant.cost_basis` = `avg_cost` ولو صفر = `unit_cost` (بتتثبت
  وقت البيع). صفحة الصنف بتعرض المكسب قطاعي/جملة/سيري (`coding_views.item_margins`). ربحية التجار
  `profit.customer_profitability` + `report_views.customer_profit` (`view_expense`).
- الهولد (`holds.py`): أوردر الأونلاين بيخصم من `Variant.quantity` (المتاح) أول ما يتسجل، والقطع اللي في أوردرات
  متجهزة/اتشحنت بتظهر "هولد في الشحن" في المخزون ونقطة البيع وتكويد الصنف؛ التحصيل بيخرّجها، والمرتجع بيرجعها للمتاح.
- الأونلاين: الربح بيتحسب بـ `OnlineOrder.status_at` (يوم التحصيل/المرتجع)، مش `updated_at`.
- مسح بيانات التجربة `reset.py` (`KEEP` = الإعدادات اللي بتفضل): الأمر `reset_test_data --yes [--keep-parties]` أو صفحة
  `reset_views.reset_data_page` (superuser بس، بكلمة السر + كلمة "امسح")، وبعد نسخة احتياطية. أوامر تانية:
  `nightly` (3 الفجر: نسخة + ملخص + النسخة لتليجرام)، `backup_db`، `debt_reminders`، `stock_alerts`،
  `telegram_test`.
- رسالة التحديث: `updates.announce_update()` بعد كل `migrate` (post_migrate) بيبعت لتليجرام عناوين الـ commits الجديدة من آخر نسخة
  (`.last_update_sha` جنب manage.py، مش في git). الأمر `announce_update [--force]`. عنوان الـ commit = سطر في الرسالة، فاكتبه بالعامية.
- المرتجعات (عميل/مورد) ليها `warehouse` (فاضي = الرئيسي): المحاسب يعملها في لوحة الإدارة من غير تأكيد، والمخزن يأكدها
  من `dispatch_views.return_receipts` (صلاحية `receive_return`، `received_by`).
- إلغاء فاتورة البيع `cancel_sale_invoice` (أكشن `cancel_sales` لـ `approve_saleinvoice` بس): بيرجّع المخزون ويعكس الفلوس
  (`CashEntry` بالسالب) وبيمسح الدفعات؛ الفاتورة المؤكدة/الملغية مابتتمسحش. الخصم أقصاه 10% (`sale_admin.MAX_DISCOUNT_PCT`)
  لغير مدير الحسابات، والتسوية مش أكتر من رصيد العميل اللي عندنا (`customer_credit_balance`).
- رصيد الإجازات `EmployeeProfile.annual_leave_days` (سنوية، 21) و`monthly_leave_days` (شهرية، 4)، والاتنين اختياري
  (فاضي = من غير حد) + `models.leave_balance(user, year, month, kind="annual"|"monthly")`. الجرد أعمى لغير مدير الحسابات،
  وقيم المخزون والمكسب في تكويد الصنف لمدير الحسابات بس.

## اتفاقيات
- اللغة عربي بس (`LANGUAGES = [("ar", ...)]`) مهما كانت لغة الموبايل. الكلام اللي Jazzmin/Django ما ترجموهوش
  في `locale/ar/LC_MESSAGES/django.po` و `djangojs.po`؛ بعد التعديل `python manage.py compile_ar` (بيعمل .mo من
  غير gettext) وارفع ملفات .mo. رسايل التحقق وزرار اختيار الملف بيتعرّبوا من JS في `middleware.py`.
- الصفحات المخصصة بتورث `admin/base.html` وبتمرر `admin.site.each_context(request)`، ومحمية بـ
  `staff_member_required` + `has_perm`. روابطها في القايمة من `trade/menu.py`.
- قوالب الصفحات بتحط `<div class="row">` جوه صف القالب على طول؛ `spirit.css` فيه إصلاح للحالة دي.
- التاريخ: استخدم `timezone.localdate()` مش `date.today()` (السيرفر UTC والنظام بتوقيت القاهرة).
- الألوان: أحمر `#fe0000` وأسود، ومتغيرات `--erp-*` للوضع الداكن. Chart.js محلي في
  `static/trade/vendor/` (مفيش CDN).
- أي تعديل في موديل → `makemigrations`، ولو بيغير أرقام قديمة فكّر في data migration تحافظ على التاريخ.
