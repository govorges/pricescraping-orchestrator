/* pricescraping panel: theme, local times, confirmations, the Jump box, and line charts. */
(function () {
  "use strict";
  var root = document.documentElement;
  var $ = function (sel, el) { return (el || document).querySelector(sel); };
  var $$ = function (sel, el) { return Array.prototype.slice.call((el || document).querySelectorAll(sel)); };

  // ---- theme: follows the system until the switch is used ----
  document.addEventListener("click", function (e) {
    if (!e.target.closest("[data-theme-toggle]")) return;
    var dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("panel-theme", root.dataset.theme); } catch (err) { /* private mode */ }
    drawCharts();
  });

  // ---- times: the server writes UTC, the page shows the viewer's own clock ----
  function localTimes(scope) {
    $$("time[data-local]", scope).forEach(function (t) {
      var d = new Date(t.dateTime);
      if (isNaN(d)) return;
      var today = d.toDateString() === new Date().toDateString();
      var hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
      t.textContent = today ? hm : d.toLocaleDateString([], { day: "numeric", month: "short" }) + " " + hm;
      t.title = d.toLocaleString();
      t.removeAttribute("data-local");
    });
  }

  // ---- confirmations and dismissals ----
  document.addEventListener("submit", function (e) {
    var ask = (e.submitter && e.submitter.dataset.confirm) || e.target.dataset.confirm;
    if (ask && !window.confirm(ask)) e.preventDefault();
  });
  document.addEventListener("click", function (e) {
    var x = e.target.closest("[data-dismiss]");
    if (x) x.closest(".flash").remove();
  });

  // ---- filter a list as you type: <input data-filter="#list"> hides children that don't match ----
  document.addEventListener("input", function (e) {
    var sel = e.target.dataset && e.target.dataset.filter;
    if (!sel) return;
    var words = e.target.value.toLowerCase().split(/\s+/).filter(Boolean);
    $$(sel + " [data-text]").forEach(function (row) {
      var text = row.dataset.text.toLowerCase();
      row.hidden = !words.every(function (w) { return text.indexOf(w) >= 0; });
    });
  });

  // ---- Jump box ----
  var palette = $("#palette"), entries = null, shown = [], at = 0;
  function openPalette() {
    if (!palette) return;
    palette.showModal();
    var input = $("input", palette);
    input.value = "";
    if (entries) return renderPalette();
    fetch(palette.dataset.src).then(function (r) { return r.json(); }).then(function (d) { entries = d; renderPalette(); });
  }
  function renderPalette() {
    var words = $("input", palette).value.toLowerCase().split(/\s+/).filter(Boolean);
    shown = (entries || []).filter(function (x) {
      var text = (x.label + " " + x.hint).toLowerCase();
      return words.every(function (w) { return text.indexOf(w) >= 0; });
    }).slice(0, 12);
    at = 0;
    var list = $("ul", palette);
    list.textContent = "";
    shown.forEach(function (x, i) {
      var li = document.createElement("li"), hint = document.createElement("span");
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", i === at ? "true" : "false");
      li.textContent = x.label;
      hint.textContent = x.hint;
      li.appendChild(hint);
      li.addEventListener("click", function () { location.href = x.url; });
      list.appendChild(li);
    });
  }
  if (palette) {
    $("input", palette).addEventListener("input", renderPalette);
    palette.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        at = (at + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % (shown.length || 1);
        $$("li", palette).forEach(function (li, i) { li.setAttribute("aria-selected", i === at ? "true" : "false"); });
      } else if (e.key === "Enter" && shown[at]) {
        location.href = shown[at].url;
      }
    });
    palette.addEventListener("click", function (e) { if (e.target === palette) palette.close(); });
  }
  document.addEventListener("click", function (e) { if (e.target.closest("[data-jump]")) openPalette(); });
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  });

  // ---- line charts ----
  // <div class="chart-wrap"><svg class="chart" data-chart='{"series":[{"name":"Newegg","points":[[ms,589],...]}],
  //   "marks":[{"t":ms,"v":482,"label":"Held for review","level":"warn"}]}'></svg></div>
  // Colours follow the order of "series" (--s1 ... --s5), so pass vendors in a stable order.
  var NS = "http://www.w3.org/2000/svg";
  function el(name, attrs, text) {
    var n = document.createElementNS(NS, name);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (text != null) n.textContent = text;
    return n;
  }
  function money(v) { return "$" + (Math.abs(v) < 100 && v % 1 ? v.toFixed(2) : Math.round(v).toLocaleString()); }
  function niceStep(span, target) {
    var raw = span / target, mag = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / mag;
    return (f > 5 ? 10 : f > 2 ? 5 : f > 1 ? 2 : 1) * mag;
  }
  function drawChart(svg) {
    var spec;
    try { spec = JSON.parse(svg.dataset.chart); } catch (err) { return; }
    var series = (spec.series || []).filter(function (s) { return s.points && s.points.length; });
    var marks = spec.marks || [];
    var W = svg.clientWidth, H = svg.clientHeight || 300;
    svg.textContent = "";
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    var wrap = svg.parentNode, empty = $(".chart-empty", wrap);
    if (empty) empty.hidden = series.length > 0;
    svg.style.display = series.length ? "" : "none";
    if (!series.length || W < 50) return;

    var xs = [], ys = [];
    series.forEach(function (s) { s.points.forEach(function (p) { xs.push(p[0]); ys.push(p[1]); }); });
    marks.forEach(function (m) { xs.push(m.t); ys.push(m.v); });
    var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
    var y0 = Math.min.apply(null, ys), y1 = Math.max.apply(null, ys);
    if (x1 === x0) { x0 -= 432e5; x1 += 432e5; }
    var pad = (y1 - y0) * 0.12 || y1 * 0.05 || 1;
    y0 -= pad; y1 += pad;
    var label = series.length <= 4;
    var left = 52, right = label ? 118 : 12, top = 10, bottom = 28;
    if (W < 520) { right = 12; label = false; }
    var X = function (t) { return left + (t - x0) / (x1 - x0) * (W - left - right); };
    var Y = function (v) { return top + (y1 - v) / (y1 - y0) * (H - top - bottom); };

    var step = niceStep(y1 - y0, 4);
    for (var v = Math.ceil(y0 / step) * step; v <= y1; v += step) {
      svg.appendChild(el("line", { x1: left, x2: W - right, y1: Y(v), y2: Y(v), "class": "grid" }));
      svg.appendChild(el("text", { x: left - 8, y: Y(v) + 4, "text-anchor": "end" }, money(v)));
    }
    var ticks = Math.max(2, Math.min(6, Math.floor((W - left - right) / 110)));
    var short = (x1 - x0) < 2 * 864e5;
    for (var i = 0; i < ticks; i++) {
      var t = x0 + (x1 - x0) * i / (ticks - 1), d = new Date(t);
      svg.appendChild(el("text", { x: X(t), y: H - 6, "text-anchor": i === 0 ? "start" : i === ticks - 1 ? "end" : "middle" },
        short ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false })
              : d.toLocaleDateString([], { day: "numeric", month: "short" })));
    }

    var ends = [];
    series.forEach(function (s, n) {
      var color = "var(--s" + (n % 5 + 1) + ")";
      s.color = color;
      var dpath = s.points.map(function (p, j) { return (j ? "L" : "M") + X(p[0]).toFixed(1) + " " + Y(p[1]).toFixed(1); }).join(" ");
      svg.appendChild(el("path", { d: dpath, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
      var last = s.points[s.points.length - 1];
      svg.appendChild(el("circle", { cx: X(last[0]), cy: Y(last[1]), r: 5, fill: color, stroke: "var(--bg)", "stroke-width": 2 }));
      ends.push({ y: Y(last[1]), x: X(last[0]), text: s.name + " " + money(last[1]) });
    });
    if (label) {
      ends.sort(function (a, b) { return a.y - b.y; });
      for (var k = 1; k < ends.length; k++) if (ends[k].y - ends[k - 1].y < 16) ends[k].y = ends[k - 1].y + 16;
      ends.forEach(function (e) { svg.appendChild(el("text", { x: Math.min(e.x + 10, W - right + 10), y: e.y + 4, "class": "name" }, e.text)); });
    }
    marks.forEach(function (m) {
      var c = "var(--" + (m.level || "warn") + ")";
      svg.appendChild(el("circle", { cx: X(m.t), cy: Y(m.v), r: 6, fill: "var(--bg)", stroke: c, "stroke-width": 2 }));
      if (m.label) svg.appendChild(el("text", { x: X(m.t) - 12, y: Y(m.v) + 4, "text-anchor": "end", "class": "name" }, m.label + ", " + money(m.v)));
    });

    // hover: a crosshair and one tooltip naming every series at the nearest moment
    var cross = el("line", { y1: top, y2: H - bottom, "class": "cross", visibility: "hidden" });
    svg.appendChild(cross);
    var tip = $(".tip", wrap);
    if (!tip) { tip = document.createElement("div"); tip.className = "tip"; tip.hidden = true; wrap.appendChild(tip); }
    var times = xs.slice().sort(function (a, b) { return a - b; });
    svg.onpointermove = function (e) {
      var box = svg.getBoundingClientRect(), px = e.clientX - box.left;
      var tt = x0 + (px - left) / (W - left - right) * (x1 - x0);
      var near = times.reduce(function (a, b) { return Math.abs(b - tt) < Math.abs(a - tt) ? b : a; });
      cross.setAttribute("x1", X(near)); cross.setAttribute("x2", X(near)); cross.setAttribute("visibility", "visible");
      tip.textContent = "";
      var head = document.createElement("div");
      head.textContent = new Date(near).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
      tip.appendChild(head);
      series.forEach(function (s) {
        var best = null;
        s.points.forEach(function (p) { if (p[0] <= near && (!best || p[0] > best[0])) best = p; });
        if (!best) return;
        var row = document.createElement("div"), key = document.createElement("i");
        key.style.background = s.color;
        row.appendChild(key);
        row.appendChild(document.createTextNode(s.name + "  " + money(best[1])));
        tip.appendChild(row);
      });
      tip.hidden = false;
      var tx = X(near) + 14;
      if (tx + tip.offsetWidth > W) tx = X(near) - 14 - tip.offsetWidth;
      tip.style.left = tx + "px"; tip.style.top = top + "px";
    };
    svg.onpointerleave = function () { cross.setAttribute("visibility", "hidden"); tip.hidden = true; };
  }
  var watcher = window.ResizeObserver ? new ResizeObserver(function (list) { list.forEach(function (r) { drawChart(r.target); }); }) : null;
  function drawCharts(scope) {
    $$("svg.chart[data-chart]", scope).forEach(function (svg) {
      if (watcher && !svg.dataset.watched) { svg.dataset.watched = "1"; watcher.observe(svg); }
      drawChart(svg);
    });
  }

  /* Rows added to and removed from a form table: <button data-add-row="#template" data-into="selector">
     clones the template, replacing __n__ with a number no other row has; <button data-remove-row>. */
  document.addEventListener("click", function (e) {
    var add = e.target.closest("[data-add-row]"), remove = e.target.closest("[data-remove-row]");
    if (add) {
      var tpl = $(add.dataset.addRow), into = $(add.dataset.into);
      if (!tpl || !into) return;
      var holder = document.createElement("tbody");
      holder.innerHTML = tpl.innerHTML.replace(/__n__/g, "n" + Date.now());
      var row = holder.firstElementChild;
      into.appendChild(row);
      var first = row.querySelector("input:not([type=hidden])");
      if (first) first.focus();
    } else if (remove) {
      var gone = remove.closest("tr");
      if (gone) gone.remove();
    }
  });

  /* A part of the page that redraws itself keeps the <details> the reader opened. */
  var opened = {};
  document.addEventListener("toggle", function (e) {
    if (e.target.id && e.target.tagName === "DETAILS") opened[e.target.id] = e.target.open;
  }, true);
  function keepOpen(scope) {
    Object.keys(opened).forEach(function (id) {
      var d = document.getElementById(id);
      if (d && (scope === document || scope.contains(d) || scope === d) && d.open !== opened[id]) d.open = opened[id];
    });
  }

  function refresh(scope) { localTimes(scope); drawCharts(scope); keepOpen(scope); }
  document.addEventListener("DOMContentLoaded", function () { refresh(document); });
  /* outerHTML swaps replace the target itself, so look at what was put in its place */
  document.addEventListener("htmx:afterSettle", function (e) { refresh(e.target && e.target.isConnected ? e.target : document); });
})();
