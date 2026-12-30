/* طرق الدفع المتعددة (كاش + محفظة + إنستاباي ...): جدول عهدة + مبلغ بيتكتب في خانة مخفية JSON.
   PaySplit({hidden: el, anchor: el, names: {id: "اسم الخزنة"}, cheques: [ids خزن الشيكات], note: "...", minRows: 2}) ← {box, sync}
   سطر على خزنة شيكات بيطلب رقم الشيك وتاريخه والبنك ({box, amount, cheque: {no, date, bank}}). */
window.PaySplit = function (o) {
  var hid = o.hidden, NAMES = o.names || {}, CHQ = (o.cheques || []).map(String);
  var box = document.createElement("div");
  box.className = "pay-split";
  o.anchor.parentNode.insertBefore(box, o.anchor.nextSibling);
  box.innerHTML = '<label class="ps-t">' + (o.title || "طرق الدفع") + '</label><table class="ps-tb"><tbody></tbody></table>' +
    '<button type="button" class="btn btn-sm btn-outline-dark ps-add" data-tip="ضيف طريقة دفع كمان">+ طريقة كمان</button>' +
    '<div class="ps-sum"></div><datalist id="bank-list"><option value="البنك الأهلي المصري"><option value="بنك مصر"><option value="البنك التجاري الدولي CIB"><option value="بنك القاهرة"><option value="QNB"></datalist>';
  var tb = box.querySelector("tbody");
  function esc(t) { return String(t).replace(/[&<>"]/g, function (c) { return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]; }); }
  function addRow(r) {
    var tr = document.createElement("tr");
    var opts = '<option value="">— العهدة —</option>' + Object.keys(NAMES).map(function (k) {
      return '<option value="' + k + '"' + (String(r.box) === k ? " selected" : "") + ">" + esc(NAMES[k]) + "</option>";
    }).join("");
    tr.innerHTML = '<td><select class="form-control ps-box" aria-label="العهدة">' + opts + "</select></td>" +
      '<td><input type="number" step="0.01" min="0" class="form-control ps-amt" placeholder="المبلغ" aria-label="المبلغ" value="' + esc(r.amount || "") + '"></td>' +
      '<td><button type="button" class="btn btn-sm btn-outline-danger ps-del" data-tip="شيل السطر ده" aria-label="شيل">✕</button></td>';
    var c = r.cheque || {};
    tr.insertAdjacentHTML("beforeend", '<td class="ps-chq" style="display:none">' +
      '<input class="form-control ps-cno" placeholder="رقم الشيك" aria-label="رقم الشيك" value="' + esc(c.no || "") + '">' +
      '<input type="date" class="form-control ps-cdate" aria-label="تاريخ الاستحقاق" data-tip="تاريخ استحقاق الشيك" value="' + esc(c.date || "") + '">' +
      '<input class="form-control ps-cbank" placeholder="البنك" aria-label="البنك" list="bank-list" value="' + esc(c.bank || "") + '"></td>');
    tb.appendChild(tr);
  }
  function sync() {
    var rows = [], sum = 0;
    tb.querySelectorAll("tr").forEach(function (tr) {
      var b = tr.querySelector(".ps-box").value, a = parseFloat(tr.querySelector(".ps-amt").value) || 0;
      var isChq = CHQ.indexOf(b) !== -1, cell = tr.querySelector(".ps-chq");
      cell.style.display = isChq ? "" : "none";
      var row = {box: b, amount: a};
      if (isChq) row.cheque = {no: tr.querySelector(".ps-cno").value.trim(), date: tr.querySelector(".ps-cdate").value,
                               bank: tr.querySelector(".ps-cbank").value.trim()};
      if (b || a) rows.push(row);
      sum += a;
    });
    hid.value = JSON.stringify(rows);
    box.querySelector(".ps-sum").textContent = "مجموع المدفوع: " + sum.toFixed(2) + (o.note ? " — " + o.note : "");
  }
  var rows = [];
  try { rows = JSON.parse(hid.value || "[]"); } catch (e) {}
  while (rows.length < (o.minRows || 1)) rows.push({box: "", amount: ""});
  rows.forEach(addRow);
  box.querySelector(".ps-add").addEventListener("click", function () { addRow({box: "", amount: ""}); sync(); });
  box.addEventListener("input", sync);
  box.addEventListener("change", sync);
  box.addEventListener("click", function (e) { if (e.target.closest(".ps-del")) { e.target.closest("tr").remove(); sync(); } });
  sync();
  return {box: box, sync: sync};
};
