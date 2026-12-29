/* pricescraping-orchestrator panel — shared UI behaviour.
   Sparklines + area charts are hand-drawn SVG (no chart lib). */
(function () {
  "use strict";

  /* ---------- theme ---------- */
  var root = document.documentElement;
  function applyTheme(t) {
    if (t === "light" || t === "dark") root.setAttribute("data-theme", t);
    else root.removeAttribute("data-theme");
  }
  try { applyTheme(localStorage.getItem("pso-theme")); } catch (e) {}
  window.toggleTheme = function () {
    var cur = root.getAttribute("data-theme");
    var sysDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    var next = cur === "dark" ? "light" : cur === "light" ? "dark" : sysDark ? "light" : "dark";
    applyTheme(next);
    try { localStorage.setItem("pso-theme", next); } catch (e) {}
  };

  /* ---------- sparklines ---------- */
  function buildSpark(el) {
    var pts = (el.dataset.spark || "").split(",").map(Number).filter(function (n) { return !isNaN(n); });
    if (pts.length < 2) { el.innerHTML = ""; return; }
    var w = 140, h = 34, p = 3;
    var min = Math.min.apply(null, pts), max = Math.max.apply(null, pts);
    // Price sparklines (.qspark) must not blow small moves up to full height: pad
    // the range to at least MIN_SPAN of the peak price, centred, so a 5% dip reads
    // as ~5% of the span rather than a cliff. Count sparklines keep min..max.
    if (el.classList.contains("qspark") && max > 0) {
      var MIN_SPAN = 0.4, need = max * MIN_SPAN;
      if (max - min < need) {
        var mid = (max + min) / 2;
        min = mid - need / 2; max = mid + need / 2;
      }
    }
    var rng = (max - min) || 1;
    var X = function (i) { return p + i * (w - 2 * p) / (pts.length - 1); };
    var Y = function (v) { return h - p - (v - min) / rng * (h - 2 * p); };
    var line = pts.map(function (v, i) { return (i ? "L" : "M") + X(i).toFixed(1) + " " + Y(v).toFixed(1); }).join(" ");
    var area = line + " L" + X(pts.length - 1).toFixed(1) + " " + h + " L" + X(0).toFixed(1) + " " + h + " Z";
    el.innerHTML =
      '<svg viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none" aria-hidden="true">' +
      '<path class="sp-area" d="' + area + '"/><path class="sp-line" d="' + line + '"/></svg>';
  }
  window.buildSparks = function (ctx) {
    (ctx || document).querySelectorAll(".spark, .qspark, .nspark").forEach(buildSpark);
  };
  window.buildSparks();
  // Belt-and-suspenders for htmx-polled panels (vitals, node cards): rebuild
  // every sparkline after any htmx swap completes, from a single listener on
  // the document rather than relying on each panel's own inline
  // hx-on::after-swap to be re-wired onto its freshly swapped-in element.
  document.body.addEventListener("htmx:afterSwap", function () { window.buildSparks(); });

  /* ---------- line chart ----------
     drawLineChart(svg, series, opts)
       series: [{ name, points: [number|null], color }]  one point per entry of opts.xs;
               color is a CSS colour (default: the series palette, in order), dashed: true
               for a line that isn't one of the compared things (e.g. the lowest price)
       opts:   { xs: [ISO dates], ref, refLabel }
     Drawn at the element's real pixel width, so text stays readable on a phone, with a
     crosshair readout on hover, touch and arrow keys. */
  var NS = "http://www.w3.org/2000/svg";
  var PALETTE = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)", "var(--s5)"];
  window.seriesColor = function (i) { return PALETTE[i] || "var(--ink-muted)"; };

  function money(v) {
    if (v == null) return "—";
    var cents = Math.abs(v) < 100 && Math.round(v) !== v;
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: cents ? 2 : 0, maximumFractionDigits: cents ? 2 : 0 });
  }
  function day(t) { return new Date(t).toLocaleDateString(undefined, { month: "short", day: "numeric" }); }
  function el(tag, attrs, cls) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (cls) e.setAttribute("class", cls);
    return e;
  }
  function niceStep(raw) {
    var mag = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / mag;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag;
  }

  window.drawLineChart = function (svg, series, opts) {
    if (!svg) return;
    svg.textContent = "";
    var H = parseFloat(svg.dataset.height) || svg.viewBox.baseVal.height || 260;
    svg.dataset.height = H;
    var W = Math.max(280, Math.round(svg.parentNode.clientWidth - 2 * parseFloat(getComputedStyle(svg.parentNode).paddingLeft || 0)));
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    var xs = opts.xs.map(function (x) { return +new Date(x); });
    var flat = [];
    series.forEach(function (s) { s.points.forEach(function (v) { if (v != null) flat.push(v); }); });
    if (!flat.length) return;
    if (opts.ref != null) flat.push(opts.ref);
    var lo = Math.min.apply(null, flat), hi = Math.max.apply(null, flat);
    // Don't zoom in on tiny moves: the axis always spans at least 40% of the peak price, so a
    // 5% change looks like 5% and not like a cliff.
    var need = hi * 0.4;
    if (hi - lo < need) { var mid = (hi + lo) / 2; lo = Math.max(0, mid - need / 2); hi = mid + need / 2; }
    var step = niceStep((hi - lo) / 4 || 1);
    lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
    var named = W > 560 && series.length > 1;
    var m = { l: 52, r: named ? 104 : 14, t: 12, b: 26 }, iw = W - m.l - m.r, ih = H - m.t - m.b;
    var t0 = xs[0], t1 = xs[xs.length - 1];
    var X = function (t) { return m.l + (t1 === t0 ? iw / 2 : (t - t0) / (t1 - t0) * iw); };
    var Y = function (v) { return m.t + ih - (v - lo) / (hi - lo) * ih; };
    function add(tag, attrs, cls) { var e = el(tag, attrs, cls); svg.appendChild(e); return e; }

    for (var v = lo; v <= hi + step / 2; v += step) {
      add("line", { x1: m.l, x2: m.l + iw, y1: Y(v), y2: Y(v) }, "grid-line");
      add("text", { x: m.l - 8, y: Y(v) + 3.5, "text-anchor": "end" }, "axis-txt").textContent = money(v);
    }
    var ticks = t1 === t0 ? 1 : Math.max(2, Math.min(6, Math.floor(iw / 90)));
    var seen = "";
    for (var i = 0; i < ticks; i++) {
      var t = ticks === 1 ? t0 : t0 + (t1 - t0) * i / (ticks - 1), label = day(t);
      if (label === seen) continue;
      seen = label;
      add("text", { x: X(t), y: H - 7, "text-anchor": ticks === 1 ? "middle" : i === 0 ? "start" : i === ticks - 1 ? "end" : "middle" }, "axis-txt").textContent = label;
    }
    if (opts.ref != null) {
      add("line", { x1: m.l, x2: m.l + iw, y1: Y(opts.ref), y2: Y(opts.ref) }, "ref");
      add("text", { x: m.l + 6, y: Y(opts.ref) - 6 }, "ref-txt").textContent = (opts.refLabel || "reference") + " " + money(opts.ref);
    }
    var ends = [];
    series.forEach(function (s, si) {
      var color = s.color || window.seriesColor(si), d = "", last = -1, first = -1;
      s.points.forEach(function (v, i) {
        if (v == null) return;
        d += (last < 0 ? "M" : "L") + X(xs[i]).toFixed(1) + " " + Y(v).toFixed(1) + " ";
        if (first < 0) first = i;
        last = i;
      });
      if (last < 0) return;
      if (series.length === 1 && last > first)
        add("path", { d: d + "L" + X(xs[last]).toFixed(1) + " " + (m.t + ih) + " L" + X(xs[first]).toFixed(1) + " " + (m.t + ih) + " Z" }, "area").style.fill = color;
      add("path", { d: d }, "line" + (s.dashed ? " dashed" : "")).style.stroke = color;
      add("circle", { cx: X(xs[last]), cy: Y(s.points[last]), r: 4 }, "end-dot").style.fill = color;
      ends.push({ y: Y(s.points[last]), name: s.label || s.name });
    });
    if (named) {
      ends.sort(function (a, b) { return a.y - b.y; });
      var floor = 0;
      ends.forEach(function (e) {
        var y = Math.max(e.y + 4, floor); floor = y + 14;
        add("text", { x: m.l + iw + 10, y: y }, "end-txt").textContent = e.name.length > 15 ? e.name.slice(0, 14) + "…" : e.name;
      });
    }

    /* crosshair readout: at any moment, each line's latest value up to then */
    var hair = add("line", { y1: m.t, y2: m.t + ih }, "hair"), dots = add("g", {});
    hair.style.display = "none";
    var box = svg.parentNode, tip = box.querySelector(".chart-tip");
    if (!tip) { tip = document.createElement("div"); tip.className = "chart-tip"; box.appendChild(tip); box.classList.add("has-tip"); }
    tip.hidden = true;
    var at = xs.length - 1;
    function show(i) {
      at = i;
      var x = X(xs[i]);
      hair.style.display = ""; hair.setAttribute("x1", x); hair.setAttribute("x2", x);
      dots.textContent = ""; tip.textContent = "";
      var head = document.createElement("div"); head.className = "tip-head";
      head.textContent = new Date(xs[i]).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
      tip.appendChild(head);
      series.forEach(function (s, si) {
        var j = i; while (j >= 0 && s.points[j] == null) j--;
        if (j < 0) return;
        var color = s.color || window.seriesColor(si), row = document.createElement("div"), key = document.createElement("i"),
            val = document.createElement("b"), name = document.createElement("span");
        key.style.borderTopColor = color; if (s.dashed) key.className = "dashed";
        val.textContent = money(s.points[j]); name.textContent = s.label || s.name;
        row.append(key, val, name); tip.appendChild(row);
        var c = el("circle", { cx: X(xs[j]), cy: Y(s.points[j]), r: 4 }, "end-dot"); c.style.fill = color; dots.appendChild(c);
      });
      tip.hidden = false;
      var scale = svg.getBoundingClientRect().width / W, px = svg.offsetLeft || 0;
      var left = svg.getBoundingClientRect().left - box.getBoundingClientRect().left + x * scale;
      tip.style.left = (left + 14 + tip.offsetWidth > box.clientWidth ? left - tip.offsetWidth - 14 : left + 14) + px * 0 + "px";
      tip.style.top = svg.getBoundingClientRect().top - box.getBoundingClientRect().top + m.t + "px";
    }
    function hide() { tip.hidden = true; hair.style.display = "none"; dots.textContent = ""; }
    svg.onpointermove = svg.onpointerdown = function (e) {
      var r = svg.getBoundingClientRect(), px = (e.clientX - r.left) / r.width * W, best = 0;
      for (var i = 1; i < xs.length; i++) if (Math.abs(X(xs[i]) - px) < Math.abs(X(xs[best]) - px)) best = i;
      show(best);
    };
    svg.onpointerleave = svg.onblur = hide;
    svg.setAttribute("tabindex", "0");
    svg.onkeydown = function (e) {
      var d = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (!d) return;
      e.preventDefault(); show(Math.max(0, Math.min(xs.length - 1, tip.hidden ? at : at + d)));
    };
  };

  // One line per vendor on a shared time axis. Vendors are scraped at different moments and
  // price the same product differently, so one line through every row would zigzag between
  // them. colorFor(vendorId, i) keeps a vendor's colour stable when others are hidden.
  window.seriesByVendor = function (rows, field, colorFor) {
    var sorted = rows.slice().sort(function (a, b) {
      return a.observed_at < b.observed_at ? -1 : a.observed_at > b.observed_at ? 1 : 0;
    });
    var vendors = [];
    sorted.forEach(function (r) { if (vendors.indexOf(r.vendor_id) === -1) vendors.push(r.vendor_id); });
    vendors.sort();
    return {
      rows: sorted,
      xs: sorted.map(function (r) { return r.observed_at; }),
      series: vendors.map(function (v, i) {
        return { name: v, color: colorFor ? colorFor(v, i) : undefined,
                 points: sorted.map(function (r) { return r.vendor_id === v ? r[field] : null; }) };
      }),
    };
  };

  window.registerChart = function (svg, fn) {
    svg._redraw = fn; fn();
    if (svg._watched) return;
    svg._watched = true;
    var width = svg.parentNode.clientWidth;
    new ResizeObserver(function () {
      if (svg.parentNode.clientWidth !== width) { width = svg.parentNode.clientWidth; svg._redraw(); }
    }).observe(svg.parentNode);
  };

  /* ---------- inline edit-row toggles (categories / vendors tables) ---------- */
  window.toggleDetails = function (id) {
    var d = document.getElementById(id);
    if (!d) return;
    d.open = !d.open;
    if (d.open) d.scrollIntoView({ block: "nearest", behavior: "smooth" });
  };

  /* ---------- slide-over ---------- */
  function openSlideover(id) {
    var el = document.getElementById(id);
    if (!el) return;
    var scrim = document.getElementById("scrim");
    if (scrim) scrim.hidden = false;
    document.querySelectorAll(".slideover").forEach(function (s) { s.hidden = s.id !== id; });
    var f = el.querySelector("[autofocus], input, select, button");
    if (f) f.focus();
  }
  function closeSlideover() {
    document.querySelectorAll(".slideover").forEach(function (s) { s.hidden = true; });
    var scrim = document.getElementById("scrim");
    if (scrim) scrim.hidden = true;
  }
  window.closeSlideover = closeSlideover;
  document.addEventListener("click", function (e) {
    var open = e.target.closest("[data-slideover]");
    if (open) { e.preventDefault(); openSlideover(open.dataset.slideover); return; }
    if (e.target.closest("[data-slideover-close]") || e.target.id === "scrim") closeSlideover();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeSlideover();
  });

  /* ---------- price-band control ---------- */
  document.querySelectorAll(".band").forEach(function (band) {
    var track = band.querySelector(".band-track");
    var minH = band.querySelector('.band-handle[data-role="min"]');
    var maxH = band.querySelector('.band-handle[data-role="max"]');
    var rangeEl = band.querySelector(".band-range");
    var minOut = band.querySelector('[data-out="min"]');
    var maxOut = band.querySelector('[data-out="max"]');
    var minInput = band.querySelector('input[data-field="min"]');
    var maxInput = band.querySelector('input[data-field="max"]');
    var scaleMax = parseFloat(band.dataset.scaleMax) || 5000;
    var step = parseFloat(band.dataset.step) || 10;
    var state = {
      min: clampPct(pctOf(parseFloat(band.dataset.min) || 0)),
      max: clampPct(pctOf(band.dataset.max === "" || band.dataset.max == null ? scaleMax : parseFloat(band.dataset.max)))
    };
    function pctOf(v) { return v / scaleMax * 100; }
    function valOf(pct) { return Math.round(pct / 100 * scaleMax / step) * step; }
    function clampPct(p) { return Math.max(0, Math.min(100, p)); }
    function render() {
      minH.style.left = state.min + "%";
      maxH.style.left = state.max + "%";
      rangeEl.style.left = state.min + "%";
      rangeEl.style.right = (100 - state.max) + "%";
      var lo = valOf(state.min), hi = valOf(state.max);
      if (minOut) minOut.textContent = "$" + lo.toLocaleString();
      if (maxOut) maxOut.textContent = hi >= scaleMax ? "no cap" : "$" + hi.toLocaleString();
      if (minInput) minInput.value = lo;
      if (maxInput) maxInput.value = hi >= scaleMax ? "" : hi;
    }
    function drag(handle, key) {
      handle.addEventListener("pointerdown", function (e) {
        e.preventDefault();
        handle.setPointerCapture(e.pointerId);
        function move(ev) {
          var r = track.getBoundingClientRect();
          var pct = clampPct((ev.clientX - r.left) / r.width * 100);
          if (key === "min") pct = Math.min(pct, state.max - 3);
          else pct = Math.max(pct, state.min + 3);
          state[key] = pct; render();
        }
        function up() { handle.removeEventListener("pointermove", move); handle.removeEventListener("pointerup", up); }
        handle.addEventListener("pointermove", move);
        handle.addEventListener("pointerup", up);
      });
    }
    if (minH && maxH) { drag(minH, "min"); drag(maxH, "max"); render(); }
  });

  /* ---------- chip editors (sync to a hidden textarea, newline-joined) ---------- */
  document.querySelectorAll("[data-chipeditor]").forEach(function (box) {
    var store = document.querySelector(box.dataset.chipeditor);
    var extra = box.dataset.chipClass || "";
    function sync() {
      var vals = [];
      box.querySelectorAll(".chip[data-val]").forEach(function (c) { vals.push(c.dataset.val); });
      if (store) store.value = vals.join("\n");
    }
    function addChip(val) {
      val = (val || "").trim();
      if (!val) return;
      var c = document.createElement("span");
      c.className = "chip " + extra;
      c.dataset.val = val;
      c.innerHTML = "";
      c.append(document.createTextNode(val + " "));
      var b = document.createElement("button");
      b.type = "button"; b.textContent = "×"; b.setAttribute("aria-label", "Remove " + val);
      b.addEventListener("click", function () { c.remove(); sync(); });
      c.appendChild(b);
      box.insertBefore(c, box.querySelector(".chip-input, .chip-add"));
      sync();
    }
    box.querySelectorAll(".chip[data-val] button").forEach(function (b) {
      b.addEventListener("click", function () { b.closest(".chip").remove(); sync(); });
    });
    var input = box.querySelector(".chip-input");
    if (input) {
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === ",") { e.preventDefault(); addChip(input.value); input.value = ""; }
      });
      input.addEventListener("blur", function () { if (input.value.trim()) { addChip(input.value); input.value = ""; } });
    }
    sync();
  });

  /* ---------- steppers (delegated, so they survive htmx swaps) ---------- */
  document.addEventListener("click", function (e) {
    var b = e.target.closest(".stepper button");
    if (!b) return;
    e.preventDefault();
    var input = b.parentNode.querySelector("input"), min = parseInt(input.min || "0", 10);
    input.value = Math.max(min, (parseInt(input.value, 10) || 0) + (b === b.parentNode.firstElementChild ? -1 : 1));
  });

  // A polled panel must not replace a form someone is in the middle of using.
  window.pollOk = function (id) {
    var box = document.getElementById(id);
    if (!box || document.hidden || box.contains(document.activeElement)) return false;
    return !Array.prototype.some.call(box.querySelectorAll("input"), function (i) { return i.value !== i.defaultValue; });
  };

  /* ---------- filter bars apply as soon as something is picked ---------- */
  document.querySelectorAll("form[data-autosubmit]").forEach(function (f) {
    function go() {
      f.querySelectorAll("select, input").forEach(function (i) { if (!i.value) i.disabled = true; });  // short, shareable URLs
      f.requestSubmit ? f.requestSubmit() : f.submit();
    }
    f.addEventListener("change", function (e) { if (e.target.tagName === "SELECT") go(); });
    var search = f.querySelector('input[type="search"]');
    if (search) search.addEventListener("search", go);  // Enter, and the clear button
    window.addEventListener("pageshow", function () { f.querySelectorAll(":disabled").forEach(function (i) { i.disabled = false; }); });
  });

  /* ---------- phone menu ---------- */
  document.addEventListener("click", function (e) {
    var btn = document.querySelector("[data-menu]"), open = document.body.classList.contains("menu-open");
    if (e.target.closest("[data-menu]")) open = !open;
    else if (open && !e.target.closest(".sidebar")) open = false;
    else return;
    document.body.classList.toggle("menu-open", open);
    btn.setAttribute("aria-expanded", String(open));
  });

  /* ---------- messages ---------- */
  document.querySelectorAll(".flash").forEach(function (f) {
    f.querySelector("[data-dismiss]").addEventListener("click", function () { f.remove(); });
    if (!f.classList.contains("error")) setTimeout(function () { f.remove(); }, 6000);  // errors wait to be read
  });

  /* ---------- keep your place when a button reloads the same page ---------- */
  var KEEP = "pso-scroll";
  document.addEventListener("submit", function (e) {
    if (e.defaultPrevented || e.target.method !== "post") return;
    try { sessionStorage.setItem(KEEP, JSON.stringify([location.pathname, window.scrollY])); } catch (err) {}
  });
  try {
    var kept = JSON.parse(sessionStorage.getItem(KEEP)); sessionStorage.removeItem(KEEP);
    if (kept && kept[0] === location.pathname) window.scrollTo(0, kept[1]);
  } catch (err) {}

  /* ---------- quick search ---------- */
  (function () {
    var dlg = document.getElementById("palette");
    if (!dlg) return;
    var input = dlg.querySelector("input"), list = dlg.querySelector("ul"), items = null, shown = [], sel = 0;
    var pages = Array.prototype.map.call(document.querySelectorAll(".nav a"), function (a) {
      return { label: Array.prototype.filter.call(a.childNodes, function (n) { return n.nodeType === 3; }).map(function (n) { return n.textContent; }).join("").trim(), hint: "Page", url: a.getAttribute("href") };
    });
    function score(label, term) {
      var l = label.toLowerCase(), at = l.indexOf(term);
      if (at === 0) return 0;
      if (at > 0) return /\s/.test(l[at - 1]) ? 1 : 2;
      return term.split(/\s+/).every(function (w) { return l.indexOf(w) !== -1; }) ? 3 : -1;
    }
    function render() {
      var term = input.value.trim().toLowerCase();
      var pool = pages.concat(items || []);
      shown = !term ? pool.slice(0, pages.length) : pool
        .map(function (x) { return { x: x, s: score(x.label, term) }; }).filter(function (r) { return r.s >= 0; })
        .sort(function (a, b) { return a.s - b.s || a.x.label.length - b.x.label.length; }).slice(0, 9).map(function (r) { return r.x; });
      sel = Math.min(sel, Math.max(0, shown.length - 1));
      list.textContent = "";
      shown.forEach(function (x, i) {
        var li = document.createElement("li"), a = document.createElement("a"), hint = document.createElement("span");
        li.setAttribute("role", "option"); li.setAttribute("aria-selected", String(i === sel));
        a.href = x.url; a.textContent = x.label; hint.textContent = x.hint; a.appendChild(hint); li.appendChild(a); list.appendChild(li);
      });
      if (!shown.length) { var li = document.createElement("li"); li.className = "none"; li.textContent = items ? "Nothing matches" : "Loading…"; list.appendChild(li); }
    }
    function open() {
      document.body.classList.remove("menu-open");
      input.value = ""; sel = 0; render(); dlg.showModal(); input.focus();
      if (!items) fetch(dlg.dataset.src).then(function (r) { return r.json(); }).then(function (d) { items = d; render(); }).catch(function () { items = []; render(); });
    }
    input.addEventListener("input", function () { sel = 0; render(); });
    dlg.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault(); if (!shown.length) return;
        sel = (sel + (e.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length; render();
      } else if (e.key === "Enter" && shown[sel]) { e.preventDefault(); location.href = shown[sel].url; }
    });
    dlg.addEventListener("click", function (e) { if (e.target === dlg) dlg.close(); });
    document.addEventListener("click", function (e) { if (e.target.closest("[data-palette]")) open(); });
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); dlg.open ? dlg.close() : open(); return; }
      if (e.key === "/" && !dlg.open && !e.ctrlKey && !e.metaKey && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
        e.preventDefault();
        var local = document.querySelector("[data-page-search]");  // the page's own filter first
        if (local) { local.focus(); local.select(); } else open();
      }
    });
  })();

  /* ---------- fade to the next page on navigation ----------
     Every link click here is a real full-page navigation (no client-side
     router), so the only way to fade "out" is: intercept the click, let the
     CSS opacity transition play, then navigate for real. Skipped entirely
     when the browser already does its own cross-document view-transition
     (Chromium) -- this is a fallback for everyone else, not a second effect
     layered on top. Registered last so e.defaultPrevented correctly reflects
     clicks the slide-over handler above already claimed. */
  if (!("startViewTransition" in document)) {
    var FADE_MS = 100;
    document.addEventListener("click", function (e) {
      if (e.defaultPrevented || e.button !== 0) return;
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      var a = e.target.closest("a[href]");
      if (!a || a.target === "_blank" || a.hasAttribute("download")) return;
      var url;
      try { url = new URL(a.href, location.href); } catch (err) { return; }
      if (url.origin !== location.origin) return;
      if (url.pathname === location.pathname && url.search === location.search && url.hash) return;
      e.preventDefault();
      document.body.classList.add("is-leaving");
      setTimeout(function () { location.href = a.href; }, FADE_MS);
    });
    // A page restored from the back/forward cache keeps its old DOM state --
    // without this it could still show mid-fade-out (opacity: 0) forever.
    window.addEventListener("pageshow", function () {
      document.body.classList.remove("is-leaving");
    });
  }
})();
