// Покадровый просмотр роликов с камер (surveillance/timelapse.html).
// Разметка: блок .js-frame-step с <video data-fps="12"> и кнопками
// [data-step="-1"], [data-step="1"]. С клавиатуры — «,» и «.» (на русской
// раскладке — те же клавиши «б» и «ю»), когда фокус внутри блока.
(function () {
  function step(video, delta) {
    if (!video.duration) {  // метаданные ещё не загружены (iPhone до первого запуска)
      video.addEventListener("loadedmetadata", function () { step(video, delta); }, { once: true });
      video.load();
      return;
    }
    var fps = Number(video.dataset.fps);
    video.pause();
    // Пока предыдущая перемотка не закончилась, currentTime уже равен её
    // цели — быстрые нажатия складываются.
    var last = Math.round(video.duration * fps) - 1;
    var frame = Math.floor(video.currentTime * fps + 0.01) + delta;
    frame = Math.max(0, Math.min(last, frame));
    // В середину кадра: на границе браузеры из-за округления показывают соседний.
    video.currentTime = (frame + 0.5) / fps;
  }

  document.querySelectorAll(".js-frame-step").forEach(function (block) {
    var video = block.querySelector("video");
    block.querySelectorAll("[data-step]").forEach(function (button) {
      button.addEventListener("click", function () { step(video, Number(button.dataset.step)); });
    });
    block.addEventListener("keydown", function (event) {
      if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
      if (event.code !== "Comma" && event.code !== "Period") return;
      event.preventDefault();
      step(video, event.code === "Comma" ? -1 : 1);
    });
  });
})();
