/* بنود بكود الصنف (مرتجع المورد ومرتجع العميل): الكود ← الاسم والتصنيف، اللون والمقاس اختيار، الرصيد تحت الكمية،
   والسعر والإجمالي. الاستخدام: ItemRows({models: function () { return {...}; }, priceInput: true/false}) */
(function () {
  "use strict";
  window.ItemRows = function (opt) {
    var GROUP = opt.group || "#items-group";
    function q(sel, root) { return (root || document).querySelector(sel); }
    function uniq(a) { return a.filter(function (x, i) { return a.indexOf(x) === i; }); }
    function opts(sel, values, cur, blank) {
      sel.innerHTML = "";
      if (blank) { var b = document.createElement("option"); b.value = ""; b.textContent = blank; sel.appendChild(b); }
      values.forEach(function (x) {
        var o = document.createElement("option"); o.value = x[0]; o.textContent = x[1];
        if (x[0] === cur) o.selected = true; sel.appendChild(o);
      });
    }
    function hint(input, cls) {
      var h = input.parentNode.querySelector("." + cls);
      if (!h) { h = document.createElement("small"); h.className = cls; input.parentNode.appendChild(h); }
      return h;
    }
    function money(n) { return (Math.round(n * 100) / 100).toLocaleString("en", {minimumFractionDigits: 2, maximumFractionDigits: 2}); }
    function codes(tr) {
      var code = q(".si-code", tr); if (!code) return;
      var M = opt.models() || {}, cur = code.value;
      if (!code._all) code._all = Array.prototype.map.call(code.options, function (o) { return [o.value, o.textContent]; });
      var list = code._all.filter(function (o) { return o[0] && (M[o[0]] || o[0] === cur); });
      opts(code, list, cur, "— اختار الكود —");
      if (window.jQuery && window.jQuery(code).data("select2")) window.jQuery(code).trigger("change.select2");
    }
    function row(tr, init) {
      var code = q(".si-code", tr), color = q(".si-color", tr), size = q(".si-size", tr);
      if (!code || !color || !size) return;
      var qty = q(".si-qty", tr), price = q(".si-price", tr) || q("input[name$='-price']", tr);
      var name = q("input[name$='-item_name']", tr), cat = q("input[name$='-category']", tr), tot = q("input[name$='-line_total']", tr);
      var m = (opt.models() || {})[code.value];
      if (!m) { if (!init) { if (name) name.value = ""; if (cat) cat.value = ""; opts(color, [], ""); opts(size, [], ""); } return; }
      if (name) name.value = m.name;
      if (cat) cat.value = m.category;           // التصنيف مش في كل الفورمز (فاتورة التوريد من غيره)
      var cc = color.value, cs = size.value;
      opts(color, uniq(m.variants.map(function (v) { return v.color; })).map(function (c) { return [c, c || "—"]; }), cc);
      var sizes = uniq(m.variants.filter(function (v) { return v.color === color.value; }).map(function (v) { return v.size; }));
      opts(size, sizes.map(function (s) { return [s, s]; }), cs);
      var v = m.variants.filter(function (x) { return x.color === color.value && x.size === size.value; })[0];
      var st = hint(qty, "si-stock");
      if (!v) { st.textContent = ""; return; }
      if (opt.noLimit) {                       // التوريد: الكمية مالهاش حد، والرصيد للمعلومة بس
        qty.removeAttribute("max");
        st.textContent = "الرصيد دلوقتي: " + v.qty;
      } else {
        qty.max = v.qty;
        st.textContent = (opt.stockLabel || "الرصيد: ") + v.qty;
        st.classList.toggle("bad", (parseInt(qty.value, 10) || 0) > v.qty);
      }
      if (opt.priceInput) {
        if (!init || !price.value) price.value = v.price.toFixed(2);
      } else if (price) {
        price.value = money(v.price);
      }
      var p = opt.priceInput ? parseFloat(price.value) || 0 : v.price;
      if (tot) tot.value = money(p * (parseInt(qty.value, 10) || 0));
    }
    function all(init) { document.querySelectorAll(GROUP + " tbody tr").forEach(function (tr) { codes(tr); row(tr, init); }); }
    function onChange(e) {
      var tr = e.target.closest && e.target.closest(GROUP + " tr");
      if (!tr) return;
      if (/si-code|si-color|si-size/.test(e.target.className)) row(tr, false);
      if (/si-qty|si-price/.test(e.target.className)) row(tr, true);
    }
    document.addEventListener("change", onChange);
    document.addEventListener("input", function (e) { if (/si-qty|si-price/.test(e.target.className)) onChange(e); });
    if (window.jQuery) {
      window.jQuery(document).on("change", GROUP + " .si-code, " + GROUP + " .si-color, " + GROUP + " .si-size", function () { row(this.closest("tr"), false); });
      window.jQuery(document).on("formset:added", function (ev, $row) { var tr = $row && $row[0] ? $row[0] : ev.target; if (tr) { codes(tr); row(tr, false); } });
    }
    document.addEventListener("formset:added", function (e) { if (e.target) { codes(e.target); row(e.target, false); } });
    var api = {refresh: function () { all(false); }};
    if (window.jQuery) window.jQuery(function () { setTimeout(function () { all(true); }, 60); });
    else document.addEventListener("DOMContentLoaded", function () { all(true); });
    return api;
  };

  /* زرار "طباعة" تحت "احفظ" */
  window.addPrintButton = function (url, tip) {
    function add() {
      var save = document.querySelector('[name="_save"]');
      if (!save || document.getElementById("print-doc")) return;
      var a = document.createElement("a");
      a.id = "print-doc"; a.href = url; a.target = "_blank";
      a.className = "btn btn-block btn-outline-danger"; a.style.marginTop = "6px";
      a.setAttribute("data-tip", tip || "افتح المستند للطباعة");
      a.innerHTML = '<i class="fas fa-print"></i> طباعة';
      var host = save.closest(".form-group") || save;
      host.parentNode.insertBefore(a, host.nextSibling);
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", add); else add();
  };
})();
