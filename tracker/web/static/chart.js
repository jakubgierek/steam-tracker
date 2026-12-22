/* Wykresy w SVG/HTML bez zewnętrznych bibliotek: liniowy (oś czasu, celownik z podpowiedzią,
   klawiatura, ukrywanie serii z legendy), słupkowy pionowy i poziome paski.
   Nazwy i wartości wstawiane przez textContent. */
(function () {
  "use strict";

  var NS = "http://www.w3.org/2000/svg";
  var HOUR = 36e5;
  var DAY = 864e5;
  var MONTHS = ["sty", "lut", "mar", "kwi", "maj", "cze", "lip", "sie", "wrz", "paź", "lis", "gru"];
  var chartCounter = 0;

  function svg(tag, attrs, parent) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }

  function html(tag, cls, parent, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }

  function niceStep(range, count) {
    var raw = range / Math.max(count, 1);
    var mag = Math.pow(10, Math.floor(Math.log10(raw)));
    var n = raw / mag;
    var s = n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10;
    return s * mag;
  }

  function yScale(min, max, count) {
    var allPositive = min >= 0;
    if (min === max) {
      var pad = Math.abs(min) * 0.1 || 100;
      min -= pad;
      max += pad;
    } else {
      var extra = (max - min) * 0.06;
      min -= extra;
      max += extra;
    }
    if (allPositive && min < 0) min = 0;
    var step = niceStep(max - min, count);
    var lo = Math.floor(min / step) * step;
    var hi = Math.ceil(max / step) * step;
    var ticks = [];
    for (var v = lo; v <= hi + step / 2; v += step) ticks.push(Math.round(v * 1e6) / 1e6);
    return { lo: lo, hi: hi, step: step, ticks: ticks };
  }

  function timeTicks(t0, t1, maxTicks) {
    var span = Math.max(t1 - t0, HOUR);
    var cands = [
      { h: 3 }, { h: 6 }, { h: 12 }, { d: 1 }, { d: 2 }, { d: 7 }, { d: 14 },
      { m: 1 }, { m: 2 }, { m: 3 }, { m: 6 }, { m: 12 }, { m: 24 }
    ];
    var c = cands[cands.length - 1];
    for (var i = 0; i < cands.length; i++) {
      var ms = cands[i].h ? cands[i].h * HOUR : cands[i].d ? cands[i].d * DAY : cands[i].m * 30.44 * DAY;
      if (span / ms <= maxTicks) { c = cands[i]; break; }
    }
    var out = [];
    var d = new Date(t0);
    if (c.h) {
      d.setMinutes(0, 0, 0);
      while (d.getHours() % c.h) d.setHours(d.getHours() + 1);
      while (d.getTime() < t0) d.setHours(d.getHours() + c.h);
      for (; d.getTime() <= t1; d.setHours(d.getHours() + c.h)) out.push(d.getTime());
      return { ticks: out, unit: "h" };
    }
    if (c.d) {
      d.setHours(0, 0, 0, 0);
      if (c.d === 7 || c.d === 14) while (d.getDay() !== 1) d.setDate(d.getDate() + 1);
      while (d.getTime() < t0) d.setDate(d.getDate() + c.d);
      for (; d.getTime() <= t1; d.setDate(d.getDate() + c.d)) out.push(d.getTime());
      return { ticks: out, unit: "d" };
    }
    d.setDate(1);
    d.setHours(0, 0, 0, 0);
    while (d.getTime() < t0 || d.getMonth() % c.m) d.setMonth(d.getMonth() + 1);
    for (; d.getTime() <= t1; d.setMonth(d.getMonth() + c.m)) out.push(d.getTime());
    return { ticks: out, unit: "m" };
  }

  function tickLabel(t, unit, first) {
    var d = new Date(t);
    if (unit === "h") {
      if (d.getHours() === 0) return d.getDate() + " " + MONTHS[d.getMonth()];
      return String(d.getHours()).padStart(2, "0") + ":00";
    }
    if (unit === "d") return d.getDate() + " " + MONTHS[d.getMonth()];
    if (d.getMonth() === 0 || first) return MONTHS[d.getMonth()] + " " + d.getFullYear();
    return MONTHS[d.getMonth()];
  }

  function nearest(xs, target) {
    var lo = 0, hi = xs.length - 1;
    while (hi - lo > 1) {
      var mid = (lo + hi) >> 1;
      if (xs[mid] < target) lo = mid; else hi = mid;
    }
    return Math.abs(xs[lo] - target) <= Math.abs(xs[hi] - target) ? lo : hi;
  }

  /**
   * cfg.series: [{ name, label (krótka etykieta na końcu linii), color: 'var(--series-1)', dash, area }]
   * data: { x: [ms...], ys: [[...], [...]] }   (null = brak wartości)
   * cfg.fmtTick(v, step), cfg.fmtValue(v), cfg.title(ms), cfg.extra(i, data) -> [{ name, text, cls }]
   */
  function line(root, cfg) {
    var data = { x: [], ys: [] };
    var uid = "stc" + (++chartCounter);
    var tooltip = html("div", "tooltip", null);
    tooltip.setAttribute("aria-hidden", "true");
    var state = null;
    var active = -1;

    function render() {
      root.textContent = "";
      root.appendChild(tooltip);
      var W = root.clientWidth;
      var H = root.clientHeight || 300;
      var n = data.x.length;
      if (!W || !n) return;

      var vals = [];
      data.ys.forEach(function (ys, si) {
        if (cfg.series[si] && cfg.series[si].hidden) return;
        ys.forEach(function (v) { if (v != null) vals.push(v); });
      });
      if (cfg.zeroLine) vals.push(0);
      if (!vals.length) vals = [0];
      var ys = yScale(Math.min.apply(null, vals), Math.max.apply(null, vals), Math.max(3, Math.round(H / 65)));
      var labels = ys.ticks.map(function (v) { return cfg.fmtTick(v, ys.step); });
      var labelW = Math.max.apply(null, labels.map(function (s) { return s.length; })) * 6.4;

      var wide = cfg.endLabels && W >= 640;
      var m = { t: 12, r: wide ? 122 : 14, b: 28, l: Math.ceil(labelW) + 14 };
      var iw = Math.max(W - m.l - m.r, 10);
      var ih = Math.max(H - m.t - m.b, 10);

      var t0 = data.x[0], t1 = data.x[n - 1];
      if (t0 === t1) { t0 -= 12 * HOUR; t1 += 12 * HOUR; }
      var sx = function (t) { return m.l + ((t - t0) / (t1 - t0)) * iw; };
      var sy = function (v) { return m.t + ih - ((v - ys.lo) / (ys.hi - ys.lo)) * ih; };

      var root_svg = svg("svg", { viewBox: "0 0 " + W + " " + H, tabindex: "0", focusable: "true" });
      root.insertBefore(root_svg, tooltip);
      var defs = svg("defs", {}, root_svg);

      function stop(grad, offset, color, opacity) {
        var st = svg("stop", { offset: offset }, grad);
        st.style.stopColor = color;
        if (opacity != null) st.style.stopOpacity = opacity;
      }
      // gradienty: linia (poziomo, przez szerokość wykresu) i wypełnienie pod nią (pionowo, zanika ku dołowi)
      cfg.series.forEach(function (s, si) {
        if (s.gradient) {
          var g = svg("linearGradient", { id: uid + "-s" + si, gradientUnits: "userSpaceOnUse",
            x1: m.l, x2: m.l + iw, y1: 0, y2: 0 }, defs);
          s.gradient.forEach(function (c, k) { stop(g, k / Math.max(s.gradient.length - 1, 1), c); });
        }
        if (s.area) {
          var a = svg("linearGradient", { id: uid + "-a" + si, gradientUnits: "userSpaceOnUse",
            x1: 0, x2: 0, y1: m.t, y2: m.t + ih }, defs);
          var c0 = s.gradient ? s.gradient[0] : s.color;
          stop(a, 0, c0, 0.36);
          stop(a, 0.65, c0, 0.08);
          stop(a, 1, c0, 0);
        }
      });

      var grid = svg("g", { "class": "grid" }, root_svg);
      var axis = svg("g", { "class": "axis" }, root_svg);
      var allHidden = cfg.series.every(function (s) { return s.hidden; });
      ys.ticks.forEach(function (v, i) {
        var y = Math.round(sy(v)) + 0.5;
        svg("line", { x1: m.l, x2: m.l + iw, y1: y, y2: y, "class": cfg.zeroLine && v === 0 ? "zero" : "" }, grid);
        if (allHidden) return;
        var t = svg("text", { x: m.l - 8, y: y + 4, "text-anchor": "end" }, axis);
        t.textContent = labels[i];
      });
      var tt = timeTicks(t0, t1, Math.max(2, Math.floor(iw / (W < 640 ? 72 : 90))));
      tt.ticks.forEach(function (t, i) {
        var x = sx(t);
        if (x < m.l - 1 || x > m.l + iw + 1) return;
        var txt = svg("text", { x: x, y: m.t + ih + 18, "text-anchor": "middle" }, axis);
        txt.textContent = tickLabel(t, tt.unit, i === 0);
      });

      var seriesG = svg("g", { "class": "series" }, root_svg);
      var ends = [];
      cfg.series.forEach(function (s, si) {
        if (s.hidden) return;
        var values = data.ys[si];
        var d = "", area = "", open = false, firstX = null, lastX = null, lastV = null;
        for (var i = 0; i < n; i++) {
          var v = values[i];
          if (v == null) {
            if (open && s.area) area += "L" + lastX.toFixed(1) + "," + (m.t + ih) + "L" + firstX.toFixed(1) + "," + (m.t + ih) + "Z";
            open = false;
            continue;
          }
          var x = sx(data.x[i]), y = sy(v);
          if (!open) {
            d += "M" + x.toFixed(1) + "," + y.toFixed(1);
            if (s.area) area += "M" + x.toFixed(1) + "," + y.toFixed(1);
            firstX = x;
            open = true;
          } else {
            d += "L" + x.toFixed(1) + "," + y.toFixed(1);
            if (s.area) area += "L" + x.toFixed(1) + "," + y.toFixed(1);
          }
          lastX = x; lastV = v;
        }
        if (open && s.area) area += "L" + lastX.toFixed(1) + "," + (m.t + ih) + "L" + firstX.toFixed(1) + "," + (m.t + ih) + "Z";
        if (s.area && area) {
          var a = svg("path", { "class": "area", d: area }, seriesG);
          a.style.fill = "url(#" + uid + "-a" + si + ")";
        }
        var p = svg("path", { "class": "line", d: d }, seriesG);
        p.style.stroke = s.gradient ? "url(#" + uid + "-s" + si + ")" : s.color;
        if (s.dash) p.setAttribute("stroke-dasharray", "5 4");
        if (n === 1 && lastV != null) {
          var c = svg("circle", { "class": "single-dot", cx: sx(data.x[0]), cy: sy(lastV), r: 4 }, seriesG);
          c.style.fill = s.color;
        }
        if (lastV != null && s.endDot && n > 1) {
          var endColor = s.gradient ? s.gradient[s.gradient.length - 1] : s.color;
          var halo = svg("circle", { "class": "end-halo", cx: lastX, cy: sy(lastV), r: 9 }, seriesG);
          halo.style.fill = endColor;
          var dot = svg("circle", { "class": "end-dot", cx: lastX, cy: sy(lastV), r: 4.5 }, seriesG);
          dot.style.fill = endColor;
        }
        if (lastV != null) ends.push({ y: sy(lastV), text: s.label || s.name, muted: !!s.dash });
      });

      if (allHidden) {
        var msg = svg("text", { "class": "empty-note", x: m.l + iw / 2, y: m.t + ih / 2, "text-anchor": "middle" }, root_svg);
        msg.textContent = "Wszystkie serie są ukryte — włącz je w legendzie nad wykresem";
      }

      if (wide && ends.length) {
        ends.sort(function (a, b) { return a.y - b.y; });
        for (var k = 1; k < ends.length; k++) {
          if (ends[k].y - ends[k - 1].y < 14) ends[k].y = ends[k - 1].y + 14;
        }
        ends.forEach(function (e) {
          var t = svg("text", { "class": "end-label" + (e.muted ? " muted" : ""), x: m.l + iw + 15, y: e.y + 4 }, root_svg);
          t.textContent = e.text;
        });
      }

      var hover = svg("g", { "class": "hover", visibility: "hidden" }, root_svg);
      var cross = svg("line", { "class": "crosshair", y1: m.t, y2: m.t + ih }, hover);
      var dots = cfg.series.map(function (s) {
        var c = svg("circle", { "class": "hover-dot", r: 4.5 }, hover);
        c.style.fill = s.color;
        return c;
      });
      var hit = svg("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" }, root_svg);
      var xs = data.x.map(sx);
      state = { sx: sx, sy: sy, xs: xs, hover: hover, cross: cross, dots: dots, m: m, iw: iw, W: W };

      function fromEvent(ev) {
        var rect = root_svg.getBoundingClientRect();
        var x = ((ev.clientX - rect.left) / rect.width) * W;
        show(nearest(xs, x));
      }
      hit.addEventListener("pointermove", fromEvent);
      hit.addEventListener("pointerdown", fromEvent);
      hit.addEventListener("pointerleave", hide);
      root_svg.addEventListener("focus", function () { show(active >= 0 ? active : n - 1); });
      root_svg.addEventListener("blur", hide);
      root_svg.addEventListener("keydown", function (ev) {
        var i = active < 0 ? n - 1 : active;
        if (ev.key === "ArrowLeft") i = Math.max(0, i - 1);
        else if (ev.key === "ArrowRight") i = Math.min(n - 1, i + 1);
        else if (ev.key === "Home") i = 0;
        else if (ev.key === "End") i = n - 1;
        else if (ev.key === "Escape") { hide(); return; }
        else return;
        ev.preventDefault();
        show(i);
      });
      if (active >= n) active = -1;
    }

    function show(i) {
      if (!state || i < 0) return;
      active = i;
      var x = state.xs[i];
      state.hover.setAttribute("visibility", "visible");
      state.cross.setAttribute("x1", x);
      state.cross.setAttribute("x2", x);
      cfg.series.forEach(function (s, si) {
        var v = data.ys[si][i];
        var dot = state.dots[si];
        if (v == null || s.hidden) { dot.setAttribute("visibility", "hidden"); return; }
        dot.setAttribute("visibility", "visible");
        dot.setAttribute("cx", x);
        dot.setAttribute("cy", state.sy(v));
      });

      tooltip.textContent = "";
      html("div", "tt-title", tooltip, cfg.title(data.x[i]));
      cfg.series.forEach(function (s, si) {
        var v = data.ys[si][i];
        if (v == null || s.hidden) return;
        var row = html("div", "tt-row", tooltip);
        var name = html("span", "tt-name", row);
        var key = html("i", "tt-key" + (s.dash ? " dashed" : ""), name);
        key.style.borderTopColor = s.color;
        name.appendChild(document.createTextNode(s.name));
        html("strong", "", row, cfg.fmtValue(v));
      });
      (cfg.extra ? cfg.extra(i, data) : []).forEach(function (e) {
        var row = html("div", "tt-row", tooltip);
        html("span", "tt-name", row, e.name);
        html("strong", e.cls || "", row, e.text);
      });
      tooltip.classList.add("is-visible");
      var tw = tooltip.offsetWidth;
      var left = x + 14;
      if (left + tw > state.m.l + state.iw) left = x - 14 - tw;  // nie zasłaniaj etykiet na końcu linii
      tooltip.style.transform = "translate(" + Math.max(0, left) + "px, " + (state.m.t + 4) + "px)";
    }

    function hide() {
      active = -1;
      if (state) state.hover.setAttribute("visibility", "hidden");
      tooltip.classList.remove("is-visible");
    }

    var lastW = 0;
    if (window.ResizeObserver) {
      new ResizeObserver(function () {
        if (root.clientWidth !== lastW) { lastW = root.clientWidth; render(); }
      }).observe(root);
    } else {
      window.addEventListener("resize", render);
    }

    return {
      update: function (next) { data = next; active = -1; render(); },
      setHidden: function (si, hidden) {
        if (si >= 0) cfg.series[si].hidden = hidden;
        active = -1;
        render();
      },
      series: cfg.series
    };
  }

  // ---------- legenda z przełącznikami serii ----------

  function readHidden(key) {
    try { return JSON.parse(window.localStorage.getItem(key) || "[]"); } catch (e) { return []; }
  }

  function writeHidden(key, names) {
    try { window.localStorage.setItem(key, JSON.stringify(names)); } catch (e) { /* bez pamięci: trudno */ }
  }

  /**
   * Zamienia element legendy na przyciski włącz/wyłącz serię. Wybór jest pamiętany w przeglądarce
   * (osobno dla każdego wykresu). Można ukryć wszystkie — wykres pokazuje wtedy podpowiedź.
   * items: [{ name, cls (klasa znacznika: key-value/key-lowest/key-invested…) }] w kolejności serii.
   */
  function legend(el, chart, items, key) {
    if (!el) return;
    var hidden = readHidden(key);
    el.textContent = "";
    el.removeAttribute("aria-hidden");
    el.setAttribute("role", "group");
    el.setAttribute("aria-label", "Pokaż lub ukryj serie");
    var buttons = items.map(function (it, si) {
      var b = html("button", "legend-item", el);
      b.type = "button";
      html("i", "key " + it.cls, b);
      b.appendChild(document.createTextNode(it.name));
      var off = hidden.indexOf(it.name) >= 0 || (it.old && hidden.indexOf(it.old) >= 0);  // old: dawna nazwa serii
      b.setAttribute("aria-pressed", String(!off));
      chart.series[si].hidden = off;
      b.addEventListener("click", function () {
        var nowOff = b.getAttribute("aria-pressed") === "true";
        b.setAttribute("aria-pressed", String(!nowOff));
        chart.setHidden(si, nowOff);
        writeHidden(key, items.filter(function (_, k) {
          return buttons[k].getAttribute("aria-pressed") !== "true";
        }).map(function (x) { return x.name; }));
      });
      return b;
    });
    chart.setHidden(-1);
  }

  // ---------- słupki pionowe (miesiące, dni) ----------

  /**
   * cfg: { labels: [...], values: [...], fmtTick, fmtValue, title(i), extra(i) -> rows, signed (kolor wg znaku),
   *        color: 'var(--series-1)', tickEvery (co który podpis osi) }
   */
  function columns(root, cfg) {
    var tooltip = html("div", "tooltip", null);
    tooltip.setAttribute("aria-hidden", "true");

    function render() {
      root.textContent = "";
      root.appendChild(tooltip);
      var W = root.clientWidth;
      var H = root.clientHeight || 220;
      var n = cfg.values.length;
      if (!W || !n) return;
      var vals = cfg.values.concat([0]);
      var ys = yScale(Math.min.apply(null, vals), Math.max.apply(null, vals), Math.max(3, Math.round(H / 60)));
      if (Math.min.apply(null, cfg.values) >= 0) ys = yScale(0, Math.max.apply(null, vals), Math.max(3, Math.round(H / 60)));
      var labels = ys.ticks.map(function (v) { return cfg.fmtTick(v, ys.step); });
      var labelW = Math.max.apply(null, labels.map(function (s) { return s.length; })) * 6.4;
      var m = { t: 10, r: 8, b: 26, l: Math.ceil(labelW) + 14 };
      var iw = Math.max(W - m.l - m.r, 10), ih = Math.max(H - m.t - m.b, 10);
      var sy = function (v) { return m.t + ih - ((v - ys.lo) / (ys.hi - ys.lo)) * ih; };
      var band = iw / n;
      var gap = Math.min(2 + band * 0.25, 10);
      var bw = Math.min(Math.max(band - gap, 1), 56);  // przy kilku słupkach nie robią się bloki
      gap = band - bw;

      var root_svg = svg("svg", { viewBox: "0 0 " + W + " " + H, tabindex: "0", focusable: "true" });
      root.insertBefore(root_svg, tooltip);
      var grid = svg("g", { "class": "grid" }, root_svg);
      var axis = svg("g", { "class": "axis" }, root_svg);
      ys.ticks.forEach(function (v, i) {
        var y = Math.round(sy(v)) + 0.5;
        svg("line", { x1: m.l, x2: m.l + iw, y1: y, y2: y, "class": v === 0 ? "zero" : "" }, grid);
        var t = svg("text", { x: m.l - 8, y: y + 4, "text-anchor": "end" }, axis);
        t.textContent = labels[i];
      });
      var every = cfg.tickEvery || Math.max(1, Math.ceil(n / Math.max(2, Math.floor(iw / 64))));
      for (var i = 0; i < n; i += every) {
        var lx = m.l + band * i + band / 2;
        var lt = svg("text", { x: lx, y: m.t + ih + 18, "text-anchor": "middle" }, axis);
        lt.textContent = cfg.labels[i];
      }
      var barsG = svg("g", { "class": "bars" }, root_svg);
      var y0 = sy(0);
      var rects = cfg.values.map(function (v, k) {
        var x = m.l + band * k + gap / 2;
        var y = sy(v);
        var h = Math.abs(y - y0);
        var r = Math.min(4, bw / 2, h);
        var top = Math.min(y, y0), bottom = Math.max(y, y0);
        // zaokrąglony tylko koniec słupka (od strony wartości), podstawa płaska przy zerze
        var d = v >= 0
          ? "M" + x + "," + bottom + "V" + (top + r) + "Q" + x + "," + top + " " + (x + r) + "," + top +
            "H" + (x + bw - r) + "Q" + (x + bw) + "," + top + " " + (x + bw) + "," + (top + r) + "V" + bottom + "Z"
          : "M" + x + "," + top + "V" + (bottom - r) + "Q" + x + "," + bottom + " " + (x + r) + "," + bottom +
            "H" + (x + bw - r) + "Q" + (x + bw) + "," + bottom + " " + (x + bw) + "," + (bottom - r) + "V" + top + "Z";
        var path = svg("path", { d: d, "class": "bar" }, barsG);
        path.style.fill = cfg.signed ? (v >= 0 ? "var(--pos)" : "var(--neg)") : (cfg.color || "var(--series-1)");
        return path;
      });
      var hit = svg("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" }, root_svg);
      var active = -1;

      function show(k) {
        if (k < 0 || k >= n) return;
        active = k;
        rects.forEach(function (r, j) { r.classList.toggle("dim", j !== k); });
        tooltip.textContent = "";
        html("div", "tt-title", tooltip, cfg.title ? cfg.title(k) : cfg.labels[k]);
        var row = html("div", "tt-row", tooltip);
        html("span", "tt-name", row, cfg.name || "Wartość");
        html("strong", cfg.signed ? (cfg.values[k] >= 0 ? "pos" : "neg") : "", row, cfg.fmtValue(cfg.values[k]));
        (cfg.extra ? cfg.extra(k) : []).forEach(function (e) {
          var r2 = html("div", "tt-row", tooltip);
          html("span", "tt-name", r2, e.name);
          html("strong", e.cls || "", r2, e.text);
        });
        tooltip.classList.add("is-visible");
        var x = m.l + band * k + band / 2;
        var tw = tooltip.offsetWidth;
        var left = x + 12;
        if (left + tw > W) left = x - 12 - tw;
        tooltip.style.transform = "translate(" + Math.max(0, left) + "px, " + (m.t + 4) + "px)";
      }
      function hide() {
        active = -1;
        rects.forEach(function (r) { r.classList.remove("dim"); });
        tooltip.classList.remove("is-visible");
      }
      function fromEvent(ev) {
        var rect = root_svg.getBoundingClientRect();
        var x = ((ev.clientX - rect.left) / rect.width) * W;
        show(Math.min(n - 1, Math.max(0, Math.floor((x - m.l) / band))));
      }
      hit.addEventListener("pointermove", fromEvent);
      hit.addEventListener("pointerdown", fromEvent);
      hit.addEventListener("pointerleave", hide);
      root_svg.addEventListener("focus", function () { show(n - 1); });
      root_svg.addEventListener("blur", hide);
      root_svg.addEventListener("keydown", function (ev) {
        var k = active < 0 ? n - 1 : active;
        if (ev.key === "ArrowLeft") k = Math.max(0, k - 1);
        else if (ev.key === "ArrowRight") k = Math.min(n - 1, k + 1);
        else if (ev.key === "Escape") { hide(); return; }
        else return;
        ev.preventDefault();
        show(k);
      });
    }

    var lastW = 0;
    if (window.ResizeObserver) {
      new ResizeObserver(function () {
        if (root.clientWidth !== lastW) { lastW = root.clientWidth; render(); }
      }).observe(root);
    } else {
      window.addEventListener("resize", render);
    }
    return { update: function (next) { for (var k in next) cfg[k] = next[k]; render(); } };
  }

  // ---------- poziome paski (podział, ranking) ----------

  /**
   * rows: [{ label, value, text (wartość do pokazania), sub (np. %), href, title, cls (kolor paska) }]
   * cfg: { signed: true = paski od środka w lewo/prawo wg znaku }
   */
  function hbars(root, rows, cfg) {
    cfg = cfg || {};
    root.textContent = "";
    var list = html("ol", "hbars" + (cfg.signed ? " signed" : ""), root);
    var max = Math.max.apply(null, rows.map(function (r) { return Math.abs(r.value); }).concat([1]));
    rows.forEach(function (r) {
      var li = html("li", "hbar", list);
      if (r.title) li.title = r.title;
      var label = html(r.href ? "a" : "span", "hbar-label", li, r.label);
      if (r.href) label.href = r.href;
      var track = html("span", "hbar-track", li);
      var bar = html("span", "hbar-fill" + (cfg.signed ? (r.value >= 0 ? " pos" : " neg") : "") + (r.cls ? " " + r.cls : ""), track);
      var pct = Math.max(Math.abs(r.value) / max * (cfg.signed ? 50 : 100), r.value ? 0.8 : 0);
      bar.style.width = pct + "%";
      if (cfg.signed) bar.style[r.value >= 0 ? "left" : "right"] = "50%";
      var val = html("span", "hbar-value" + (cfg.signed ? (r.value >= 0 ? " pos" : " neg") : ""), li, r.text);
      if (r.sub) html("span", "hbar-sub", val, r.sub);
    });
  }

  window.StChart = { line: line, columns: columns, hbars: hbars, legend: legend, MONTHS: MONTHS };
})();
