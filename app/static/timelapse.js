// Плеер роликов камеры (surveillance/timelapse.html). Ролики суточные,
// играют подряд. День выбирается в календаре: зелёные — есть ролик, синий —
// тот, что открыт сейчас; при переходе в следующие сутки синий переезжает.
// Покадрово — кнопки [data-step] и клавиши «,» и «.» (на русской раскладке
// те же «б» и «ю»); на краю суток шаг переходит в соседние.
(function () {
  var block = document.querySelector(".js-timelapse");
  if (!block) return;
  var video = block.querySelector("video");
  var fps = Number(video.dataset.fps);
  var calendar = block.querySelector(".js-timelapse-calendar");
  var days = Array.prototype.map.call(calendar.querySelectorAll("[data-src]"), function (el) {  // старые первыми
    return { day: el.dataset.day, src: el.dataset.src, button: null };
  });
  var current = days.length - 1;
  var lang = document.documentElement.lang || "ru";

  function add(parent, tag, className, text) {
    var el = document.createElement(tag);
    el.className = className;
    el.textContent = text;
    parent.appendChild(el);
    return el;
  }

  function ymd(d) {
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  }

  // Календарь текущего месяца целыми неделями, с числами соседних месяцев.
  // Ролики хранятся неделю: в начале месяца они ещё в прошлом — тогда сверху
  // добавляются недели, начиная с первого ролика.
  function renderCalendar() {
    var month = new Date(days[days.length - 1].day + "T00:00");
    month.setDate(month.getDate() + 1);  // последний ролик — за вчера: 1-го числа месяц уже новый
    month.setDate(1);
    var end = new Date(month.getFullYear(), month.getMonth() + 1, 0);
    end.setDate(end.getDate() + (7 - end.getDay()) % 7);  // до воскресенья
    var date = new Date(Math.min(month, new Date(days[0].day + "T00:00")));
    date.setDate(date.getDate() - (date.getDay() + 6) % 7);  // с понедельника

    var box = add(calendar, "div", "border rounded p-2", "");
    var name = new Intl.DateTimeFormat(lang, { month: "long", year: "numeric" }).format(month);
    add(box, "div", "fw-semibold text-center mb-1", name.charAt(0).toUpperCase() + name.slice(1));
    var grid = add(box, "div", "archive-cal-grid", "");
    var weekday = new Intl.DateTimeFormat(lang, { weekday: "short" });
    var full = new Intl.DateTimeFormat(lang, { day: "numeric", month: "long" });
    for (var i = 0; i < 7; i++) add(grid, "div", "cal-head", weekday.format(new Date(2026, 0, 5 + i)));  // 05.01.2026 — понедельник
    for (; date <= end; date.setDate(date.getDate() + 1)) {
      var key = ymd(date);
      var index = days.findIndex(function (d) { return d.day === key; });
      var button = add(grid, "button", "btn btn-sm " + (index < 0 ? "cal-off" : "cal-rec"), date.getDate());
      button.type = "button";
      button.disabled = index < 0;
      if (date.getMonth() !== month.getMonth()) button.classList.add("cal-other");
      if (index >= 0) {
        button.title = full.format(date);
        days[index].button = button;
        button.addEventListener("click", open.bind(null, index, true, false));
      }
    }
  }

  function mark() {
    days.forEach(function (d, i) {
      d.button.classList.toggle("cal-playing", i === current);
      if (i === current) d.button.setAttribute("aria-current", "date");
      else d.button.removeAttribute("aria-current");
    });
  }

  function lastFrame() { return Math.round(video.duration * fps) - 1; }

  // В середину кадра: на границе браузеры из-за округления показывают соседний.
  function show(frame) { video.currentTime = (frame + 0.5) / fps; }

  function open(index, play, fromEnd) {
    current = index;
    mark();
    video.src = days[index].src;
    if (fromEnd) {
      video.addEventListener("loadedmetadata", function () { show(lastFrame()); }, { once: true });
    }
    video.load();
    if (play) {
      var started = video.play();
      if (started) started.catch(function () {});  // прервано новым выбором дня
    }
  }

  function step(delta) {
    if (!video.duration) {  // метаданные ещё не загружены (iPhone до первого запуска)
      video.addEventListener("loadedmetadata", function () { step(delta); }, { once: true });
      if (video.networkState !== video.NETWORK_LOADING) video.load();
      return;
    }
    video.pause();
    // Пока предыдущая перемотка не закончилась, currentTime уже равен её
    // цели — быстрые нажатия складываются.
    var frame = Math.min(lastFrame(), Math.floor(video.currentTime * fps + 0.01)) + delta;
    if (frame < 0) {
      if (current > 0) open(current - 1, false, true);
    } else if (frame > lastFrame()) {
      if (current < days.length - 1) open(current + 1, false);
    } else {
      show(frame);
    }
  }

  renderCalendar();
  mark();
  block.querySelectorAll("[data-step]").forEach(function (button) {
    button.addEventListener("click", function () { step(Number(button.dataset.step)); });
  });
  video.addEventListener("ended", function () {
    if (current < days.length - 1) open(current + 1, true);
  });
  document.addEventListener("keydown", function (event) {
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if (event.target.closest && event.target.closest("input, textarea, select, [contenteditable]")) return;
    if (event.code !== "Comma" && event.code !== "Period") return;
    event.preventDefault();
    step(event.code === "Comma" ? -1 : 1);
  });
})();
