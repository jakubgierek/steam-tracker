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
    var points = raw.map(function (p) { return { t: dayMs(p.d), v: p.v, i: p.i, r: p.r, s: p.s, ic: p.ic, iw: p.iw }; });
    var visible = points;
    var withSteam = !!opts.steam;

    var series = [
      { name: "Wartość", color: "var(--series-1)", gradient: ["var(--series-1)", "var(--series-1-end)"], area: true,
        endDot: true }
    ];
    if (withSteam) series.push({ name: "Wg Steama", label: "Steam", color: "var(--series-2)" });
    series.push({ name: "Zainwestowano", color: "var(--reference)", dash: true });

    var chart = StChart.line(el, {
      series: series,
      endLabels: true,
      fmtTick: f.tick,
      fmtValue: f.money,
      title: function (t) { return dateLong(t); },
      extra: function (i) {
        var p = visible[i];
        var rows = [{ name: "Zysk/strata", text: f.signed(p.v - p.i), cls: signClass(p.v - p.i) }];
        if (p.r) rows.push({ name: "Zrealizowany", text: f.signed(p.r), cls: signClass(p.r) });
        if (p.ic && p.iw) {
          rows.push({ name: "Zainw. gotówką", text: f.money(p.ic) });
          rows.push({ name: "Zainw. środkami Steam", text: f.money(p.iw) });
        }
        return rows;
      }
    });

    var tbody = document.getElementById("portfolio-table");
    function apply(days) {
      visible = sliceByDays(points, days);
      var ys = [visible.map(function (p) { return p.v; })];
      if (withSteam) ys.push(visible.map(function (p) { return p.s; }));
      ys.push(visible.map(function (p) { return p.i; }));
      chart.update({ x: visible.map(function (p) { return p.t; }), ys: ys });
      if (tbody) {
        tbody.textContent = "";
        visible.slice().reverse().forEach(function (p) {
          var tr = document.createElement("tr");
          cell(tr, dateLong(p.t));
          cell(tr, f.money(p.v), "num");
          if (withSteam) cell(tr, f.money(p.s), "num");
          cell(tr, f.money(p.i), "num");
          cell(tr, f.signed(p.v - p.i), "num " + signClass(p.v - p.i));
          tbody.appendChild(tr);
        });
      }
    }
    var legendItems = [{ name: withSteam ? "Wartość (wycena)" : "Wartość", old: "Wartość (gotówka)", cls: "key-value" }];
    if (withSteam) legendItems.push({ name: "Wartość wg Steama", cls: "key-lowest" });
    legendItems.push({ name: "Zainwestowano", cls: "key-invested" });
    rangeButtons(el.closest(".card"), apply);
    apply(0);
    StChart.legend(el.closest(".card").querySelector(".legend"), chart, legendItems, "st-legend-portfolio");
  }

  // ---------- przedmiot ----------

  function itemChart(opts) {
    var raw = readJSON("price-data");
    var el = document.getElementById("price-chart");
    if (!raw || !raw.prices || !raw.prices.length || !el) return;
    var f = formats(opts.symbol);
    var points = raw.prices.map(function (p) {
      return { t: dayMs(p.d), m: p.m, l: p.l, n: p.n, h: p.h, c: p.c, e: p.e };
    });
    var avg = raw.avg;
    var visible = points;
    var withCash = points.some(function (p) { return p.c != null; });

    var series = withCash ? [
      { name: "Wycena", label: raw.mixed ? "Skinport" : "Wycena", color: "var(--series-1)", gradient: ["var(--series-1)", "var(--series-1-end)"],
        area: true, endDot: true },
      { name: "Mediana Steam", label: "Steam", color: "var(--series-2)" }
    ] : [
      { name: "Mediana", color: "var(--series-1)", area: true, endDot: true },
      { name: "Najniższa", color: "var(--series-2)" }
    ];
    if (avg) series.push({ name: "Śr. zakup", color: "var(--reference)", dash: true });

    var chart = StChart.line(el, {
      series: series,
      endLabels: true,
      fmtTick: f.tick,
      fmtValue: f.money,
      title: function (t) { return dateLong(t); },
      extra: function (i) {
        var p = visible[i];
        var rows = [];
        var main = withCash ? p.c : p.m;
        if (avg && main != null) rows.push({ name: "Do Twojej ceny", text: f.signed(main - avg), cls: signClass(main - avg) });
        if (withCash && p.e && raw.mixed) rows.push({ name: "Wycena", text: "szacunek ze Steama" });
        if (withCash && p.l != null) rows.push({ name: "Najniższa Steam", text: f.money(p.l) });
        if (p.n != null) rows.push({ name: p.h ? "Sprzedaż Steam (dzień)" : "Sprzedaż Steam (24 h)", text: nf0.format(p.n) });
        if (p.h) rows.push({ name: "Źródło", text: "historia Steama" });
        return rows;
      }
    });

    var tbody = document.getElementById("price-table");
    function apply(days) {
      visible = sliceByDays(points, days);
      var ys = withCash
        ? [visible.map(function (p) { return p.c; }), visible.map(function (p) { return p.m; })]
        : [visible.map(function (p) { return p.m; }), visible.map(function (p) { return p.l; })];
      if (avg) ys.push(visible.map(function () { return avg; }));
      chart.update({ x: visible.map(function (p) { return p.t; }), ys: ys });
      if (tbody) {
        tbody.textContent = "";
        visible.slice().reverse().forEach(function (p) {
          var tr = document.createElement("tr");
          cell(tr, dateLong(p.t) + (p.h ? " · historia" : ""));
          if (withCash) cell(tr, (p.c == null ? "—" : (p.e ? "≈ " : "") + f.money(p.c)), "num");
          cell(tr, f.money(p.m), "num");
          cell(tr, f.money(p.l), "num");
          cell(tr, p.n == null ? "—" : nf0.format(p.n), "num");
          tbody.appendChild(tr);
        });
      }
    }
    var legendItems = withCash
      ? [{ name: raw.mixed ? "Wycena (Skinport)" : "Wycena", old: "Wycena gotówkowa", cls: "key-value" },
         { name: "Mediana na Steamie", cls: "key-lowest" }]
      : [{ name: "Mediana transakcji", cls: "key-value" }, { name: "Najniższa oferta", cls: "key-lowest" }];
    if (avg) legendItems.push({ name: "Twoja śr. cena zakupu", cls: "key-invested" });
    rangeButtons(el.closest(".card"), apply);
    apply(0);
    StChart.legend(el.closest(".card").querySelector(".legend"), chart, legendItems, "st-legend-item");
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

  // ---------- podpowiedzi nazw (combobox) ----------

  function combobox(root) {
    var input = root.querySelector("input");
    var list = root.querySelector("[role=listbox]");
    var items = [];
    var active = -1;
    var timer = null;
    var controller = null;
    var lastQuery = null;

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
      active = -1;
    }

    function setActive(i) {
      var opts = list.querySelectorAll("[role=option]");
      opts.forEach(function (o, k) { o.setAttribute("aria-selected", String(k === i)); });
      active = i;
      if (i >= 0 && opts[i]) {
        input.setAttribute("aria-activedescendant", opts[i].id);
        opts[i].scrollIntoView({ block: "nearest" });
      } else {
        input.removeAttribute("aria-activedescendant");
      }
    }

    function choose(i) {
      if (!items[i]) return;
      input.value = items[i].name;
      lastQuery = input.value;
      close();
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }

    function render(data) {
      list.textContent = "";
      items = data.items || [];
      if (!items.length) {
        var li = document.createElement("li");
        li.className = "combo-empty";
        li.textContent = data.catalog ? "Brak pasujących przedmiotów" : "Katalog przedmiotów jeszcze się pobiera";
        list.appendChild(li);
      }
      items.forEach(function (it, i) {
        var li = document.createElement("li");
        li.id = list.id + "-opt-" + i;
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", "false");
        if (it.image) {
          var img = document.createElement("img");
          img.src = it.image;
          img.alt = "";
          img.width = 40;
          img.height = 30;
          img.loading = "lazy";
          img.onerror = function () { img.style.visibility = "hidden"; };
          li.appendChild(img);
        } else {
          var ph = document.createElement("span");
          ph.className = "combo-noimg";
          li.appendChild(ph);
        }
        var text = document.createElement("span");
        text.className = "combo-name";
        text.textContent = it.name;
        li.appendChild(text);
        if (it.kind) {
          var kind = document.createElement("span");
          kind.className = "combo-kind";
          kind.textContent = it.kind;
          li.appendChild(kind);
        }
        li.addEventListener("mousedown", function (ev) { ev.preventDefault(); choose(i); });
        list.appendChild(li);
      });
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      active = -1;
    }

    function query() {
      var q = input.value.trim();
      if (q === lastQuery) return;
      lastQuery = q;
      if (q.length < 2 || /^https?:/i.test(q)) { close(); return; }
      if (controller) controller.abort();
      controller = window.AbortController ? new AbortController() : null;
      fetch("/api/suggest?q=" + encodeURIComponent(q), controller ? { signal: controller.signal } : {})
        .then(function (r) { return r.json(); })
        .then(function (data) { if (input.value.trim() === q) render(data); })
        .catch(function () { /* przerwane albo brak sieci */ });
    }

    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(query, 120);
    });
    input.addEventListener("keydown", function (ev) {
      var open = !list.hidden && items.length;
      if (ev.key === "ArrowDown") {
        if (list.hidden) { lastQuery = null; query(); return; }
        ev.preventDefault();
        setActive(Math.min(items.length - 1, active + 1));
      } else if (ev.key === "ArrowUp" && open) {
        ev.preventDefault();
        setActive(Math.max(0, active - 1));
      } else if (ev.key === "Enter" && open && active >= 0) {
        ev.preventDefault();
        choose(active);
      } else if (ev.key === "Escape" && !list.hidden) {
        ev.preventDefault();
        close();
      }
    });
    input.addEventListener("blur", function () { setTimeout(close, 100); });
    input.addEventListener("focus", function () {
      if (input.value.trim().length >= 2 && !items.length) { lastQuery = null; query(); }
    });
  }

  document.querySelectorAll("[data-combo]").forEach(combobox);

  document.addEventListener("click", function (ev) {
    var chip = ev.target.closest && ev.target.closest("[data-fill]");
    if (!chip) return;
    var target = document.querySelector(chip.getAttribute("data-fill"));
    if (target) { target.value = chip.getAttribute("data-value"); target.focus(); }
  });

  // ---------- potwierdzenia ----------

  document.addEventListener("submit", function (ev) {
    var msg = ev.target.getAttribute && ev.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) ev.preventDefault();
  });

  // ---------- analiza ----------

  function pctText(x) {
    if (x == null) return "";
    return nf1.format(x * 100) + "%";
  }

  function signedPct(x) {
    if (x == null) return "";
    return (x > 0 ? "+" : x < 0 ? "−" : "") + nf1.format(Math.abs(x) * 100) + "%";
  }

  function analysis(opts) {
    var raw = readJSON("analysis-data");
    if (!raw) return;
    var f = formats(opts.symbol);

    // zysk/strata w czasie
    var el = document.getElementById("pl-chart");
    if (el && raw.pl.length) {
      var points = raw.pl.map(function (p) { return { t: dayMs(p.d), pl: p.pl, pls: p.pls }; });
      var visible = points;
      var series = [{ name: "Zysk/strata", color: "var(--series-1)", gradient: ["var(--series-1)", "var(--series-1-end)"],
                      endDot: true }];
      if (opts.steam) series.push({ name: "Wg Steama", label: "Steam", color: "var(--series-2)" });
      var chart = StChart.line(el, {
        series: series, endLabels: true, zeroLine: true, fmtTick: f.tick, fmtValue: f.signed,
        title: function (t) { return dateLong(t); }
      });
      var apply = function (days) {
        visible = sliceByDays(points, days);
        var ys = [visible.map(function (p) { return p.pl; })];
        if (opts.steam) ys.push(visible.map(function (p) { return p.pls; }));
        chart.update({ x: visible.map(function (p) { return p.t; }), ys: ys });
      };
      rangeButtons(el.closest(".card"), apply);
      apply(0);
      var items = [{ name: opts.steam ? "Zysk/strata (wycena)" : "Zysk/strata", old: "Zysk/strata (gotówka)", cls: "key-value" }];
      if (opts.steam) items.push({ name: "Zysk/strata wg Steama", cls: "key-lowest" });
      StChart.legend(el.closest(".card").querySelector(".legend"), chart, items, "st-legend-pl");
    }

    // gotówka i środki Steam w czasie
    var fEl = document.getElementById("funds-chart");
    if (fEl && raw.funds_series.length) {
      var fPoints = raw.funds_series.map(function (p) { return { t: dayMs(p.d), c: p.c, w: p.w }; });
      var fVisible = fPoints;
      var fChart = StChart.line(fEl, {
        series: [{ name: "Gotówka", color: "var(--series-1)", endDot: true },
                 { name: "Środki Steam", label: "Steam", color: "var(--series-2)", endDot: true }],
        endLabels: true, fmtTick: f.tick, fmtValue: f.money,
        title: function (t) { return dateLong(t); },
        extra: function (i) {
          var p = fVisible[i];
          var sum = (p.c || 0) + (p.w || 0);
          var rows = [{ name: "Razem", text: f.money(sum) }];
          if (sum) rows.push({ name: "Udział gotówki", text: pctText(p.c / sum) });
          return rows;
        }
      });
      var fApply = function (days) {
        fVisible = sliceByDays(fPoints, days);
        fChart.update({ x: fVisible.map(function (p) { return p.t; }),
                        ys: [fVisible.map(function (p) { return p.c; }), fVisible.map(function (p) { return p.w; })] });
      };
      rangeButtons(fEl.closest(".card"), fApply);
      fApply(0);
      StChart.legend(fEl.closest(".card").querySelector(".legend"), fChart,
                     [{ name: "Gotówka", cls: "key-cash" }, { name: "Środki Steam", cls: "key-steam" }], "st-legend-funds");
    }

    // zmiana dzienna
    var dEl = document.getElementById("daily-chart");
    if (dEl && raw.daily.length) {
      StChart.columns(dEl, {
        labels: raw.daily.map(function (p) { var d = new Date(dayMs(p.d)); return d.getDate() + " " + MONTHS[d.getMonth()]; }),
        values: raw.daily.map(function (p) { return p.v; }),
        signed: true, name: "Zmiana", fmtTick: f.tick, fmtValue: f.signed,
        title: function (k) { return dateLong(dayMs(raw.daily[k].d)); },
        extra: function (k) { return [{ name: "Wartość portfela", text: f.money(raw.daily[k].value) }]; }
      });
    } else if (dEl) {
      dEl.outerHTML = '<p class="empty">Za mało dni z cenami.</p>';
    }

    // zakupy w miesiącach
    var mEl = document.getElementById("monthly-chart");
    if (mEl && raw.monthly.length) {
      StChart.columns(mEl, {
        labels: raw.monthly.map(function (m) {
          var p = m.month.split("-");
          return MONTHS[+p[1] - 1] + (p[1] === "01" || raw.monthly.length <= 12 ? " " + p[0].slice(2) : "");
        }),
        values: raw.monthly.map(function (m) { return m.spent; }),
        name: "Zakupy", color: "var(--series-1)", fmtTick: f.tick, fmtValue: f.money,
        title: function (k) {
          var p = raw.monthly[k].month.split("-");
          return MONTHS[+p[1] - 1] + " " + p[0];
        },
        extra: function (k) {
          var m = raw.monthly[k];
          var rows = [{ name: "Transakcje kupna", text: nf0.format(m.buys) }];
          if (m.spent_cash && m.spent_steam) {
            rows.push({ name: "Gotówką", text: f.money(m.spent_cash) });
            rows.push({ name: "Środkami Steam", text: f.money(m.spent_steam) });
          } else if (m.spent) {
            rows.push({ name: "Zapłacone", text: m.spent_cash ? "gotówką" : "środkami Steam" });
          }
          if (m.received) rows.push({ name: "Sprzedaże", text: f.money(m.received) });
          return rows;
        }
      });
    } else if (mEl) {
      mEl.outerHTML = '<p class="empty">Brak zakupów.</p>';
    }

    function bars(id, rows, cfg) {
      var box = document.getElementById(id);
      if (!box) return;
      if (!rows.length) { box.innerHTML = '<p class="empty">Brak danych.</p>'; return; }
      StChart.hbars(box, rows, cfg);
    }
    bars("cat-bars", raw.categories.map(function (c) {
      return { label: c.label, value: c.value, text: f.money(c.value), sub: pctText(c.share),
               title: c.count + " poz. · zysk/strata " + f.signed(c.pl) };
    }));
    bars("top-bars", raw.top.map(function (t) {
      return { label: t.label, value: t.value, text: f.money(t.value), sub: pctText(t.share),
               href: t.id ? "/item/" + t.id : null, title: t.qty + " szt. · zysk/strata " + f.signed(t.pl) };
    }));
    bars("bw-bars", raw.best_worst.map(function (b) {
      return { label: b.label, value: b.value, text: f.signed(b.value), sub: signedPct(b.pct), href: "/item/" + b.id };
    }), { signed: true });
    bars("mk-bars", raw.funds.filter(function (m) { return m.invested; }).map(function (m) {
      return { label: m.label, value: m.invested, text: f.money(m.invested), sub: pctText(m.share), cls: m.key,
               title: "wydane łącznie " + f.money(m.spent) + " · ze sprzedaży " + f.money(m.received) };
    }));
  }

  window.StPanel = { portfolio: portfolio, itemChart: itemChart, positionsTable: positionsTable, analysis: analysis };
})();
