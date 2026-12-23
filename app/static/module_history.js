// Графики и журнал событий модуля автоматики (garage_modules/_history.html).
// Требует Chart.js и адаптер дат.
(function () {
  // Проверенный порядок цветов: соседние различимы и при дальтонизме.
  var SERIES = {
    light: ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
    dark: ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]
  };
  var FORMATS = {minute: "HH:mm", hour: "HH:mm", day: "dd.MM", week: "dd.MM"};
  var KEY = "moduleHistoryHours";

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
    var hours = 24, charts = [], last = null, request = 0;
    try { hours = parseInt(localStorage.getItem(KEY), 10) || 24; } catch (e) { /* память браузера закрыта */ }
    var place = box.querySelector("[data-history-charts]"), empty = box.querySelector("[data-history-empty]");
    var logBox = box.querySelector("[data-history-log]"), list = logBox.querySelector("ul");
    var buttons = Array.from(box.querySelectorAll("[data-hours]"));
    if (!buttons.some(function (b) { return +b.dataset.hours === hours; })) hours = 24;

    function mark() {
      buttons.forEach(function (b) {
        var on = +b.dataset.hours === hours;
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", on);
      });
    }

    function options(unit, first, data) {
      var muted = css("--bs-secondary-color"), near = (data.to - data.from) / 150;
      return {
        responsive: true, maintainAspectRatio: false, animation: false, normalized: true,
        interaction: {mode: "index", intersect: false},
        scales: {
          x: {type: "time", min: data.from, max: data.to, time: {unit: data.to - data.from > 2 * 86400000 ? "day" : undefined, displayFormats: FORMATS, tooltipFormat: "dd.MM HH:mm"},
              ticks: {maxRotation: 0, autoSkipPadding: 16, color: muted}, grid: {display: false}},
          y: {title: {display: true, text: unit, color: muted}, ticks: {color: muted, maxTicksLimit: 6},
              grid: {color: css("--bs-border-color-translucent")}, beginAtZero: true,
              // над кривыми — место для подписей событий
              afterDataLimits: function (scale) { if (first && data.events.length) scale.max += (scale.max - scale.min) * .35; }}
        },
        plugins: {
          legend: {display: true, position: "bottom", labels: {color: css("--bs-body-color"), usePointStyle: true, pointStyle: "line"}},
          tooltip: {usePointStyle: true, callbacks: {
            labelPointStyle: function () { return {pointStyle: "line", rotation: 0}; },
            footer: function (items) {
              if (!items.length) return "";
              var at = items[0].parsed.x;
              return data.events.filter(function (e) { return Math.abs(e.at - at) <= Math.max(near, 30000); })
                .slice(0, 8).map(function (e) { return e.text; });
            }
          }},
          moduleEvents: {events: data.events, labels: first, ink: css("--bs-body-color"), muted: muted,
                         danger: css("--bs-danger"), surface: css("--bs-body-bg")}
        }
      };
    }

    function render() {
      var data = last, dark = document.documentElement.dataset.bsTheme === "dark";
      var some = data.times.length > 0;
      empty.hidden = some || data.events.length > 0;
      place.hidden = !some;
      if (charts.length !== data.charts.length) {
        charts.forEach(function (c) { c.destroy(); });
        place.textContent = "";
        charts = data.charts.map(function (_chart, i) {
          var wrap = document.createElement("div"), canvas = document.createElement("canvas");
          wrap.style.cssText = "position:relative;height:" + (i ? 180 : 320) + "px";
          if (i) wrap.className = "mt-3";
          canvas.setAttribute("role", "img");
          wrap.appendChild(canvas);
          place.appendChild(wrap);
          return new Chart(canvas, {type: "line", data: {datasets: []}, options: {}, plugins: [eventLines]});
        });
      }
      charts.forEach(function (chart, i) {
        var info = data.charts[i], colors = SERIES[dark ? "dark" : "light"];
        // Скрытое нажатием в легенде остаётся скрытым и после обновления.
        var hidden = chart.data.datasets.filter(function (_d, k) { return !chart.isDatasetVisible(k); })
          .map(function (d) { return d.label; });
        chart.canvas.setAttribute("aria-label", info.lines.map(function (l) { return l.name; }).join(", ") + ", " + info.unit);
        chart.options = options(info.unit, i === 0, data);
        chart.data.datasets = info.lines.map(function (line) {
          return {label: line.name, borderColor: colors[line.color - 1], backgroundColor: colors[line.color - 1],
                  borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, tension: 0, hidden: hidden.indexOf(line.name) >= 0,
                  data: data.times.map(function (at, k) { return {x: at, y: line.values[k]}; })};
        });
        chart.update("none");
      });
      logBox.hidden = !data.events.length;
      var scroll = list.scrollTop;
      list.textContent = "";
      data.events.slice().reverse().forEach(function (e) {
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

    function load() {
      var mine = ++request;
      return fetch(box.dataset.url + "?hours=" + hours, {credentials: "same-origin", cache: "no-store"})
        .then(function (resp) { if (!resp.ok) throw new Error(resp.status); return resp.json(); })
        .then(function (data) {
          if (mine !== request) return;   // уже выбран другой период
          last = data;
          render();
        })
        .catch(function () {});           // нет связи — остаётся прежний график
    }

    buttons.forEach(function (b) {
      b.addEventListener("click", function () {
        hours = +b.dataset.hours;
        try { localStorage.setItem(KEY, hours); } catch (e) { /* не запомнится */ }
        mark();
        load();
      });
    });
    mark();
    load();
    var timer = setInterval(function () {
      if (!document.body.contains(box)) {   // страницу подменили
        clearInterval(timer);
        theme.disconnect();
        charts.forEach(function (c) { c.destroy(); });
      } else if (!document.hidden) load();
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
