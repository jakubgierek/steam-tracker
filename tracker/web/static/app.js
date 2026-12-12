/* Logika stron panelu: wykresy z zakresem, tabela danych, sortowanie i filtr pozycji, potwierdzenia. */
(function () {
  "use strict";

  var DAY = 864e5;
  var MONTHS = window.StChart ? window.StChart.MONTHS : [];
  // jak po stronie serwera: zawsze odstęp co 3 cyfry (1 234,56), przecinek dziesiętny
  function group(n) { return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0"); }
  function fixed(v, digits) {
    var s = Math.abs(v).toFixed(digits).split(".");
    return group(s[0]) + (digits ? "," + s[1] : "");
  }
  var nf2 = { format: function (v) { return fixed(v, 2); } };
  var nf0 = { format: function (v) { return fixed(Math.round(v), 0); } };
  var nf1 = { format: function (v) { var s = fixed(v, 1); return s.slice(-2) === ",0" ? s.slice(0, -2) : s; } };

  function formats(symbol) {
    function money(c) {
      if (c == null) return "—";
      return (c < 0 ? "−" : "") + nf2.format(Math.abs(c) / 100) + " " + symbol;
    }
    function signed(c) {
      if (c == null) return "—";
      return (c > 0 ? "+" : c < 0 ? "−" : "") + nf2.format(Math.abs(c) / 100) + " " + symbol;
    }
    function tick(c, step) {
      var v = c / 100, a = Math.abs(v), sign = v < 0 ? "−" : "";
      if (a >= 1e6) return sign + nf1.format(a / 1e6) + " mln";
      if (a >= 1e4 && step >= 100000) return sign + nf1.format(a / 1e3) + " tys.";
      if (step < 100) return sign + nf2.format(a);
      return sign + nf0.format(a);
    }
    return { money: money, signed: signed, tick: tick };
  }

  function signClass(v) { return v > 0 ? "pos" : v < 0 ? "neg" : ""; }

  function dayMs(d) {
    var p = d.split("-");
    return new Date(+p[0], +p[1] - 1, +p[2], 12).getTime();
  }

  function dateLong(t, withTime) {
    var d = new Date(t);
    var s = d.getDate() + " " + MONTHS[d.getMonth()] + " " + d.getFullYear();
    if (withTime) s += ", " + String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    return s;
  }

  function readJSON(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }

  function cell(tr, text, cls) {
    var td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    tr.appendChild(td);
  }

  function rangeButtons(card, onChange) {
    var group = card.querySelector(".range");
    if (!group) return;
    group.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-days]");
      if (!b) return;
      group.querySelectorAll("button").forEach(function (x) { x.setAttribute("aria-pressed", String(x === b)); });
      onChange(+b.dataset.days);
    });
  }

  function sliceByDays(points, days) {
    if (!days || !points.length) return points;
    var cutoff = points[points.length - 1].t - days * DAY;
    return points.filter(function (p) { return p.t >= cutoff; });
  }

  // ---------- portfel ----------

  function portfolio(opts) {
    var raw = readJSON("series-data");
    var el = document.getElementById("portfolio-chart");
    if (!raw || !raw.length || !el) return;
    var f = formats(opts.symbol);
    var points = raw.map(function (p) { return { t: dayMs(p.d), v: p.v, i: p.i, r: p.r }; });
    var visible = points;

    var chart = StChart.line(el, {
      series: [
        { name: "Wartość", color: "var(--series-1)", area: true },
        { name: "Zainwestowano", color: "var(--reference)", dash: true }
      ],
      endLabels: true,
      fmtTick: f.tick,
      fmtValue: f.money,
      title: function (t) { return dateLong(t); },
      extra: function (i) {
        var p = visible[i];
        var rows = [{ name: "Zysk/strata", text: f.signed(p.v - p.i), cls: signClass(p.v - p.i) }];
        if (p.r) rows.push({ name: "Zrealizowany", text: f.signed(p.r), cls: signClass(p.r) });
        return rows;
      }
    });

    var tbody = document.getElementById("portfolio-table");
    function apply(days) {
      visible = sliceByDays(points, days);
      chart.update({
        x: visible.map(function (p) { return p.t; }),
        ys: [visible.map(function (p) { return p.v; }), visible.map(function (p) { return p.i; })]
      });
      if (tbody) {
        tbody.textContent = "";
        visible.slice().reverse().forEach(function (p) {
          var tr = document.createElement("tr");
          cell(tr, dateLong(p.t));
          cell(tr, f.money(p.v), "num");
          cell(tr, f.money(p.i), "num");
          cell(tr, f.signed(p.v - p.i), "num " + signClass(p.v - p.i));
          tbody.appendChild(tr);
        });
      }
    }
    rangeButtons(el.closest(".card"), apply);
    apply(0);
  }

  // ---------- przedmiot ----------

  function itemChart(opts) {
    var raw = readJSON("price-data");
    var el = document.getElementById("price-chart");
    if (!raw || !raw.prices || !raw.prices.length || !el) return;
    var f = formats(opts.symbol);
    var points = raw.prices.map(function (p) { return { t: Date.parse(p.t), m: p.m, l: p.l, n: p.n }; });
    var avg = raw.avg;
    var visible = points;

    var series = [
      { name: "Mediana", color: "var(--series-1)" },
      { name: "Najniższa", color: "var(--series-2)" }
    ];
    if (avg) series.push({ name: "Śr. zakup", color: "var(--reference)", dash: true });

    var chart = StChart.line(el, {
      series: series,
      endLabels: true,
      fmtTick: f.tick,
      fmtValue: f.money,
      title: function (t) { return dateLong(t, true); },
      extra: function (i) {
        var p = visible[i];
        var rows = [];
        if (avg && p.m != null) rows.push({ name: "Do Twojej ceny", text: f.signed(p.m - avg), cls: signClass(p.m - avg) });
        if (p.n != null) rows.push({ name: "Sprzedaż (24 h)", text: nf0.format(p.n) });
        return rows;
      }
    });

    var tbody = document.getElementById("price-table");
    function apply(days) {
      visible = sliceByDays(points, days);
      var ys = [visible.map(function (p) { return p.m; }), visible.map(function (p) { return p.l; })];
      if (avg) ys.push(visible.map(function () { return avg; }));
      chart.update({ x: visible.map(function (p) { return p.t; }), ys: ys });
      if (tbody) {
        tbody.textContent = "";
        visible.slice().reverse().forEach(function (p) {
          var tr = document.createElement("tr");
          cell(tr, dateLong(p.t, true));
          cell(tr, f.money(p.m), "num");
          cell(tr, f.money(p.l), "num");
          cell(tr, p.n == null ? "—" : nf0.format(p.n), "num");
          tbody.appendChild(tr);
        });
      }
    }
    rangeButtons(el.closest(".card"), apply);
    apply(0);
  }

  // ---------- tabela pozycji ----------

  function positionsTable() {
    var table = document.getElementById("positions");
    if (!table) return;
    var tbody = table.tBodies[0];
    var rows = Array.prototype.slice.call(tbody.rows);
    var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
    var filter = document.getElementById("pos-filter");
    var closed = document.getElementById("show-closed");
    var count = document.getElementById("pos-count");
    var collator = new Intl.Collator("pl", { sensitivity: "base", numeric: true });

    function updateCount() {
      var showClosed = closed && closed.checked;
      var shown = rows.filter(function (r) {
        return !r.classList.contains("is-hidden") && (showClosed || !r.classList.contains("is-closed"));
      }).length;
      var total = rows.filter(function (r) { return showClosed || !r.classList.contains("is-closed"); }).length;
      count.textContent = shown === total ? "Pozycji: " + total : "Pokazano " + shown + " z " + total;
    }

    function sortBy(index, dir) {
      var numeric = heads[index].dataset.sort === "num";
      rows.sort(function (a, b) {
        var x = a.cells[index].dataset.v, y = b.cells[index].dataset.v;
        var r = numeric && index !== 7 ? (parseFloat(x) || 0) - (parseFloat(y) || 0) : collator.compare(x, y);
        return dir === "ascending" ? r : -r;
      });
      rows.forEach(function (r) { tbody.appendChild(r); });
      heads.forEach(function (h, i) {
        if (i === index) h.setAttribute("aria-sort", dir); else h.removeAttribute("aria-sort");
      });
      try { localStorage.setItem("st-sort", JSON.stringify([index, dir])); } catch (e) { /* bez zapisu */ }
    }

    heads.forEach(function (h, i) {
      if (!h.dataset.sort) return;
      h.tabIndex = 0;
      function go() {
        var cur = h.getAttribute("aria-sort");
        var dir = cur === "descending" ? "ascending" : cur === "ascending" ? "descending" : (i === 0 ? "ascending" : "descending");
        sortBy(i, dir);
      }
      h.addEventListener("click", go);
      h.addEventListener("keydown", function (ev) { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } });
    });

    try {
      var saved = JSON.parse(localStorage.getItem("st-sort") || "null");
      if (saved && heads[saved[0]]) sortBy(saved[0], saved[1]);
    } catch (e) { /* domyślne sortowanie */ }

    if (filter) {
      filter.addEventListener("input", function () {
        var q = filter.value.trim().toLowerCase();
        rows.forEach(function (r) { r.classList.toggle("is-hidden", q !== "" && r.dataset.name.indexOf(q) === -1); });
        updateCount();
      });
    }
    if (closed) {
      closed.addEventListener("change", function () {
        table.classList.toggle("show-closed", closed.checked);
        updateCount();
      });
    }
    updateCount();
  }

  // ---------- potwierdzenia ----------

  document.addEventListener("submit", function (ev) {
    var msg = ev.target.getAttribute && ev.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) ev.preventDefault();
  });

  window.StPanel = { portfolio: portfolio, itemChart: itemChart, positionsTable: positionsTable };
})();
