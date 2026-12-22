// Плеер роликов камеры (surveillance/timelapse.html). Ролики суточные,
// играют подряд: «Неделя» — просто начать с первого дня.
// Покадрово — кнопки [data-step] и клавиши «,» и «.» (на русской раскладке
// те же «б» и «ю»); на краю суток шаг переходит в соседние.
(function () {
  var block = document.querySelector(".js-timelapse");
  if (!block) return;
  var video = block.querySelector("video");
  var fps = Number(video.dataset.fps);
  var days = Array.prototype.slice.call(block.querySelectorAll("[data-src]"));  // старые первыми
  var current = days.length - 1;
  var title = block.querySelector(".js-timelapse-day");

  function lastFrame() { return Math.round(video.duration * fps) - 1; }

  // В середину кадра: на границе браузеры из-за округления показывают соседний.
  function show(frame) { video.currentTime = (frame + 0.5) / fps; }

  function open(index, play, fromEnd) {
    current = index;
    days.forEach(function (button, i) { button.classList.toggle("active", i === index); });
    title.textContent = days[index].textContent;
    video.src = days[index].dataset.src;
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

  days.forEach(function (button, i) {
    button.addEventListener("click", function () { open(i, true); });
  });
  block.querySelectorAll("[data-days]").forEach(function (button) {
    button.addEventListener("click", function () {
      open(Math.max(0, days.length - Number(button.dataset.days)), true);
    });
  });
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
