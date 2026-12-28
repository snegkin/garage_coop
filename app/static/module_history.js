// Графики и журнал событий модуля автоматики (garage_modules/_history.html).
// Требует Chart.js, адаптер дат, hammer.js, плагин масштаба и chart_inertia.js.
(function () {
  // Проверенный порядок цветов: соседние различимы и при дальтонизме.
  var SERIES = {
    light: ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
    dark: ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]
  };
  var FORMATS = {minute: "HH:mm", hour: "HH:mm", day: "dd.MM", week: "dd.MM"};
  var HOUR = 3600000, HOURS_KEY = "moduleHistoryHours", TYPE_KEY = "moduleHistoryType";

  function remembered(key, value) {
    try { return localStorage.getItem(key) || value; } catch (e) { return value; }   // память браузера закрыта
  }
  function remember(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* не запомнится */ } }

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

  // Вертикальные линии событий. Подписи — только на первом графике и где есть
  // место; важные занимают его первыми, остальное — в подсказке и журнале.
  var eventLines = {
    id: "moduleEvents",
    beforeDatasetsDraw: function (chart) {
      var opts = chart.options.plugins.moduleEvents, area = chart.chartArea, ctx = chart.ctx, x = chart.scales.x;
      if (!opts || !opts.events) return;
      ctx.save();
      opts.events.forEach(function (e) {
        var px = x.getPixelForValue(e.at);
        if (px < area.left || px > area.right) return;
        ctx.beginPath();
        ctx.strokeStyle = e.kind === "alarm" ? opts.danger : e.kind === "main" ? opts.ink : opts.muted;
        ctx.globalAlpha = e.kind === "alarm" || e.kind === "main" ? .9 : .45;
        ctx.lineWidth = e.kind === "main" ? 1.5 : 1;
        ctx.setLineDash(e.kind === "off" || e.kind === "info" ? [3, 3] : []);
        ctx.moveTo(px, area.top);
        ctx.lineTo(px, area.bottom);
        ctx.stroke();
      });
      ctx.restore();
    },
    afterDatasetsDraw: function (chart) {
      var opts = chart.options.plugins.moduleEvents, area = chart.chartArea, ctx = chart.ctx, x = chart.scales.x;
      if (!opts || !opts.labels) return;
      var taken = [], rank = {main: 0, alarm: 1, on: 2, off: 3, info: 4};
      ctx.save();
      ctx.font = "11px " + css("--bs-body-font-family");
      ctx.textBaseline = "bottom";
      ctx.textAlign = "right";
      ctx.lineJoin = "round";
      opts.events.slice().sort(function (a, b) { return rank[a.kind] - rank[b.kind] || a.at - b.at; }).forEach(function (e) {
        var px = x.getPixelForValue(e.at);
        if (px < area.left + 12 || px > area.right) return;
        if (taken.some(function (other) { return Math.abs(other - px) < 15; })) return;
        taken.push(px);
        ctx.save();
        ctx.translate(px - 1, area.top + 3);
        ctx.rotate(-Math.PI / 2);
        var text = e.text.length > 26 ? e.text.slice(0, 25) + "…" : e.text;
        ctx.strokeStyle = opts.surface;
        ctx.lineWidth = 4;
        ctx.strokeText(text, 0, 0);
        ctx.fillStyle = e.kind === "alarm" ? opts.danger : e.kind === "main" ? opts.ink : opts.muted;
        ctx.fillText(text, 0, 0);
        ctx.restore();
      });
      ctx.restore();
    }
  };

  function two(n) { return String(n).padStart(2, "0"); }
  function when(ms) {
    var d = new Date(ms);
    return two(d.getDate()) + "." + two(d.getMonth() + 1) + " " + two(d.getHours()) + ":" + two(d.getMinutes());
  }

  function init(box) {
    var hours = remembered(HOURS_KEY, "24"), type = remembered(TYPE_KEY, "line");
    var charts = [], last = null, request = 0, view = null, live = true, busy = false, timer = null;
    var place = box.querySelector("[data-history-charts]"), empty = box.querySelector("[data-history-empty]");
    var logBox = box.querySelector("[data-history-log]"), list = logBox.querySelector("ul");
    var periods = Array.from(box.querySelectorAll("[data-hours]")), types = Array.from(box.querySelectorAll("[data-chart-type]"));
    if (!periods.some(function (b) { return b.dataset.hours === hours; })) hours = "24";
    if (type !== "bar") type = "line";

    function mark(buttons, key, value) {
      buttons.forEach(function (b) {
        b.classList.toggle("active", b.dataset[key] === value);
        b.setAttribute("aria-pressed", b.dataset[key] === value);
      });
    }

    function period() { var now = Date.now(); live = true; view = {min: now - hours * HOUR, max: now}; }

    // Масштаб и сдвиг — общие для всех графиков модуля.
    function moved(chart) {
      view = {min: chart.scales.x.min, max: chart.scales.x.max};
      live = last && view.max >= last.now - 120000;
      charts.forEach(function (c) {
        if (c === chart) return;
        c.options.scales.x.min = view.min;
        c.options.scales.x.max = view.max;
        c.update("none");
      });
      showLog();
      clearTimeout(timer);
      timer = setTimeout(load, 300);   // для нового масштаба — свои точки, подробнее или реже
    }

    function options(info, first, data, inertia) {
      var muted = css("--bs-secondary-color");
      return {
        responsive: true, maintainAspectRatio: false, animation: false, normalized: true,
        interaction: {mode: "index", intersect: false},
        scales: {
          x: {type: "time", offset: false, min: view.min, max: view.max,
              time: {unit: view.max - view.min > 48 * HOUR ? "day" : undefined, displayFormats: FORMATS, tooltipFormat: "dd.MM HH:mm"},
              ticks: {maxRotation: 0, autoSkipPadding: 16, color: muted}, grid: {display: false}},
          y: {title: {display: true, text: info.unit, color: muted}, ticks: {color: muted, maxTicksLimit: 6},
              grid: {color: css("--bs-border-color-translucent")}, beginAtZero: info.from_zero,
              // над кривыми — место для подписей событий
              afterDataLimits: function (scale) { if (first && data.events.length) scale.max += (scale.max - scale.min) * .35; }}
        },
        plugins: {
          legend: {display: true, position: "bottom",
                   labels: {color: css("--bs-body-color"), usePointStyle: true, pointStyle: type === "bar" ? "rect" : "line"}},
          tooltip: {usePointStyle: true, callbacks: {
            label: function (item) {
              return item.dataset.label + ": " + item.parsed.y.toLocaleString(document.documentElement.lang, {maximumFractionDigits: 2});
            },
            labelPointStyle: function () { return {pointStyle: type === "bar" ? "rect" : "line", rotation: 0}; },
            footer: function (items) {
              if (!items.length) return "";
              var at = items[0].parsed.x, near = Math.max((view.max - view.min) / 150, 30000);
              return data.events.filter(function (e) { return Math.abs(e.at - at) <= near; })
                .slice(0, 8).map(function (e) { return e.text; });
            }
          }},
          zoom: {
            zoom: {wheel: {enabled: true}, pinch: {enabled: true}, mode: "x",
                   onZoom: function (e) { moved(e.chart); }},
            pan: {enabled: true, mode: "x",
                  onPanStart: function () { busy = true; inertia.stop(); },
                  onPan: function (e) { moved(e.chart); },
                  onPanComplete: function () { busy = false; inertia.start(); }},
            limits: {x: {min: data.first, max: data.now, minRange: 10 * 60000}}
          },
          moduleEvents: {events: data.events, labels: first, ink: css("--bs-body-color"), muted: muted,
                         danger: css("--bs-danger"), surface: css("--bs-body-bg")}
        }
      };
    }

    function build(data) {
      charts.forEach(function (c) { c.inertia.stop(); c.destroy(); });
      place.textContent = "";
      charts = data.charts.map(function (info, i) {
        var wrap = document.createElement("div"), canvas = document.createElement("canvas"), chart;
        wrap.style.cssText = "position:relative;height:" + (i ? 180 : 320) + "px";
        if (i) wrap.className = "mt-3";
        canvas.setAttribute("role", "img");
        wrap.appendChild(canvas);
        place.appendChild(wrap);
        var inertia = chartInertia(canvas, function () { return chart; });
        // Плагин масштаба подключает жесты при создании — настройки нужны сразу.
        chart = new Chart(canvas, {type: type, data: {datasets: []}, options: options(info, i === 0, data, inertia), plugins: [eventLines]});
        chart.inertia = inertia;
        canvas.style.setProperty("touch-action", "pan-y", "important");   // страница под пальцем прокручивается
        return chart;
      });
    }

    // Столбцы всех линий стоят рядом, поэтому их меньше, чем точек: соседние усредняются.
    function points(line, lines) {
      var all = last.times.map(function (at, k) { return {x: at, y: line.values[k]}; });
      if (type === "line") return all;
      var step = (view.max - view.min) / Math.max(8, Math.floor(place.clientWidth / (lines * 4 + 4))), groups = {};
      all.forEach(function (p) {
        if (p.y === null) return;
        var at = Math.floor(p.x / step) * step + step / 2;
        (groups[at] = groups[at] || []).push(p.y);
      });
      return Object.keys(groups).map(Number).sort(function (a, b) { return a - b; }).map(function (at) {
        return {x: at, y: groups[at].reduce(function (a, b) { return a + b; }, 0) / groups[at].length};
      });
    }

    function style(color) {
      if (type === "line") return {borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0};
      return {borderColor: color, backgroundColor: color, borderWidth: 0, barThickness: 4};
    }

    function showLog() {
      var events = last.events.filter(function (e) { return e.at >= view.min && e.at <= view.max; });
      logBox.hidden = !last.events.length;
      var scroll = list.scrollTop;
      list.textContent = "";
      events.reverse().forEach(function (e) {
        var row = document.createElement("li"), time = document.createElement("span"), text = document.createElement("span");
        time.className = "text-muted me-2";
        time.textContent = when(e.at);
        text.textContent = e.text;
        if (e.kind === "alarm") text.className = "text-danger";
        if (e.kind === "main") text.className = "fw-semibold";
        row.append(time, text);
        list.appendChild(row);
      });
      list.scrollTop = scroll;
    }

    function render() {
      var data = last, colors = SERIES[document.documentElement.dataset.bsTheme === "dark" ? "dark" : "light"];
      empty.hidden = !data.empty;
      place.hidden = data.empty;
      if (charts.length !== data.charts.length) build(data);
      charts.forEach(function (chart, i) {
        var info = data.charts[i];
        // Скрытое нажатием в легенде остаётся скрытым и после обновления.
        var hidden = chart.data.datasets.filter(function (_d, k) { return !chart.isDatasetVisible(k); })
          .map(function (d) { return d.label; });
        chart.canvas.setAttribute("aria-label", info.lines.map(function (l) { return l.name; }).join(", ") + ", " + info.unit);
        chart.config.type = type;
        chart.options = options(info, i === 0, data, chart.inertia);
        chart.data.datasets = info.lines.map(function (line) {
          return Object.assign({label: line.name, hidden: hidden.indexOf(line.name) >= 0,
            data: points(line, info.lines.length)}, style(colors[line.color - 1]));
        });
        chart.update("none");
      });
      showLog();
    }

    // С запасом в один экран по сторонам: при сдвиге есть что показать сразу.
    function load() {
      var mine = ++request, span = view.max - view.min;
      return fetch(box.dataset.url + "?from=" + Math.floor(view.min - span) + "&to=" + Math.ceil(view.max + span),
                   {credentials: "same-origin", cache: "no-store"})
        .then(function (resp) { if (!resp.ok) throw new Error(resp.status); return resp.json(); })
        .then(function (data) {
          if (mine !== request) return;   // уже выбран другой период
          if (busy) { clearTimeout(timer); timer = setTimeout(load, 300); return; }   // график держат пальцем
          last = data;
          render();
        })
        .catch(function () {});           // нет связи — остаётся прежний график
    }

    function reset() {
      charts.forEach(function (c) { c.inertia.stop(); });
      period();
      load();
    }

    periods.forEach(function (b) {
      b.addEventListener("click", function () {
        hours = b.dataset.hours;
        remember(HOURS_KEY, hours);
        mark(periods, "hours", hours);
        reset();
      });
    });
    types.forEach(function (b) {
      b.addEventListener("click", function () {
        type = b.dataset.chartType;
        remember(TYPE_KEY, type);
        mark(types, "chartType", type);
        if (last) render();
      });
    });
    box.querySelector("[data-history-reset]").addEventListener("click", reset);
    mark(periods, "hours", hours);
    mark(types, "chartType", type);
    reset();
    var refresh = setInterval(function () {
      if (!document.body.contains(box)) {   // страницу подменили
        clearInterval(refresh);
        theme.disconnect();
        charts.forEach(function (c) { c.inertia.stop(); c.destroy(); });
      } else if (!document.hidden && !busy && live) {   // смотрят прошлое — не трогаем
        var span = view.max - view.min;
        view = {min: Date.now() - span, max: Date.now()};
        load();
      }
    }, 60000);
    var theme = new MutationObserver(function () { if (last) render(); });
    theme.observe(document.documentElement, {attributes: true, attributeFilter: ["data-bs-theme"]});
  }

  // Скрипт выполняется заново при каждой подмене страницы — уже готовые пропускаем.
  document.querySelectorAll("[data-module-history]").forEach(function (box) {
    if (box.dataset.ready) return;
    box.dataset.ready = "1";
    init(box);
  });
})();
