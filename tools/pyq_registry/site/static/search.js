// Search over search-index.json. Results are built with textContent, never innerHTML.
(function () {
  var box = document.getElementById("q");
  var list = document.getElementById("results");
  if (!box || !list) return;
  var entries = null;
  function haystack(e) {
    return [e.title].concat(e.packages || [], e.functions || []).join(" ").toLowerCase();
  }
  function render() {
    var q = box.value.trim().toLowerCase();
    list.textContent = "";
    if (!q || !entries) return;
    entries.filter(function (e) { return haystack(e).indexOf(q) >= 0; })
      .slice(0, 50).forEach(function (e) {
        var li = document.createElement("li");
        var a = document.createElement("a");
        a.setAttribute("href", e.url);
        a.textContent = e.title;
        li.appendChild(a);
        var d = e.latest_digits === null ? "—" : e.latest_digits.toFixed(1) + " digits";
        if (e.sizes_without_digits) d += " (" + e.sizes_without_digits + " sizes without digits)";
        if (e.not_comparable) d += " (" + e.not_comparable + " not comparable)";
        li.appendChild(document.createTextNode(" " + d + " · " + (e.latest_date || "no runs yet")));
        list.appendChild(li);
      });
  }
  box.addEventListener("input", render);
  fetch("search-index.json").then(function (r) { return r.json(); })
    .then(function (j) { entries = j; render(); })
    .catch(function () { list.textContent = "Search is unavailable."; });
})();
