// Marks each row of the pair table against the chosen digits threshold.
(function () {
  var sel = document.getElementById("threshold");
  if (!sel) return;
  function apply() {
    var t = parseFloat(sel.value);
    document.querySelectorAll("#runs tbody tr").forEach(function (tr) {
      var cell = tr.querySelector(".mark");
      if (!cell) return;
      var raw = tr.getAttribute("data-digits");
      var d = raw === null || raw === "" ? NaN : parseFloat(raw);
      cell.textContent = isNaN(d) ? "—" : (d >= t ? "✓" : "✗");
    });
  }
  sel.addEventListener("change", apply);
  apply();
})();
