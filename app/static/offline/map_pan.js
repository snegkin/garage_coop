/* Перетаскивание схемы мышью (garage_map/view.html и offline/map.js): тянем
 * саму рамку прокрутки. Пальцем её двигает браузер. enabled() — можно ли
 * сейчас тянуть (в правке схемы левая кнопка занята рамкой выделения). */
window.mapPan = function (wrap, enabled) {
  var from = null, moved = false;
  function scrollable() {
    return (!enabled || enabled()) && (wrap.scrollWidth > wrap.clientWidth + 1 || wrap.scrollHeight > wrap.clientHeight + 1);
  }
  function stop() { from = null; wrap.style.cursor = scrollable() ? "grab" : ""; }
  wrap.addEventListener("pointerenter", function () { if (!from) stop(); });
  wrap.addEventListener("pointerdown", function (evt) {
    moved = false;
    if (evt.pointerType === "touch" || evt.button !== 0 || !scrollable()) return;
    // щелчок по полосе прокрутки — не наш
    var r = wrap.getBoundingClientRect();
    if (evt.clientX - r.left - wrap.clientLeft >= wrap.clientWidth || evt.clientY - r.top - wrap.clientTop >= wrap.clientHeight) return;
    from = [evt.clientX, evt.clientY, wrap.scrollLeft, wrap.scrollTop];
  });
  wrap.addEventListener("pointermove", function (evt) {
    if (!from) return;
    if (!(evt.buttons & 1)) { stop(); return; }  // кнопку отпустили за пределами окна
    var dx = evt.clientX - from[0], dy = evt.clientY - from[1];
    if (!moved) {
      if (Math.abs(dx) + Math.abs(dy) < 5) return;  // дрогнула рука — это щелчок
      moved = true;
      wrap.style.cursor = "grabbing";
      try { wrap.setPointerCapture(evt.pointerId); } catch (e) { /* тянем и без захвата */ }
    }
    wrap.scrollLeft = from[2] - dx;
    wrap.scrollTop = from[3] - dy;
  });
  wrap.addEventListener("pointerup", stop);
  wrap.addEventListener("pointercancel", stop);
  wrap.addEventListener("dragstart", function (evt) { evt.preventDefault(); });  // снимок-подложка не «вытаскивается»
  // после перетаскивания карточку под курсором не открываем
  wrap.addEventListener("click", function (evt) {
    if (!moved) return;
    moved = false;
    evt.stopPropagation();
    evt.preventDefault();
  }, true);
};
