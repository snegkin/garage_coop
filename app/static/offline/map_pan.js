/* Управление схемой (garage_map/view.html и offline/map.js): перетаскивание
 * мышью — тянем саму рамку прокрутки (пальцем её двигает браузер), масштаб —
 * колесом и двумя пальцами. opts:
 *   enabled() — можно ли сейчас тянуть и сводить пальцы (в правке схемы они
 *     заняты выделением и сдвигом фигур; колесо работает и там);
 *   drag() — можно ли тянуть мышью, если это не то же, что enabled (при
 *     подключении гаражей мышь рисует рамку, а пальцы — масштаб);
 *   min, max, getZoom(), setZoom(z) — масштаб; redraw() — перерисовать. */
window.mapPan = function (wrap, opts) {
  var enabled = opts.enabled, canDrag = opts.drag || enabled;
  var from = null, moved = false;
  function scrollable() {
    return (!canDrag || canDrag()) && (wrap.scrollWidth > wrap.clientWidth + 1 || wrap.scrollHeight > wrap.clientHeight + 1);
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

  // --- масштаб. Пока крутят колесо или сводят пальцы, меняется только размер
  // svg; перерисовка — в конце: она дорогая и убрала бы фигуру из-под пальца.
  var timer = null;
  // Точка схемы, что была под (x, y), окажется под (toX, toY).
  function zoomAt(z, x, y, toX, toY) {
    var svg = wrap.querySelector("svg"), old = opts.getZoom(), before = svg.getBoundingClientRect();
    z = Math.max(opts.min, Math.min(opts.max, z));
    var px = (x - before.left) / before.width, py = (y - before.top) / before.height;
    if (z !== old) {
      svg.setAttribute("width", before.width * z / old);
      svg.setAttribute("height", before.height * z / old);
      opts.setZoom(z);
    }
    var after = svg.getBoundingClientRect();
    wrap.scrollLeft += after.left + px * after.width - toX;
    wrap.scrollTop += after.top + py * after.height - toY;
    return z !== old;
  }
  function finish() { clearTimeout(timer); timer = null; opts.redraw(); }

  wrap.addEventListener("wheel", function (evt) {
    if (evt.shiftKey || !evt.deltaY || from) return;  // Shift — прокрутка вбок
    var delta = evt.deltaY * (evt.deltaMode === 1 ? 33 : evt.deltaMode === 2 ? 400 : 1);
    // Ctrl — так приходит сведение пальцев на тачпаде, шаги там мелкие
    var factor = Math.exp(-Math.max(-200, Math.min(200, delta)) * (evt.ctrlKey ? 0.01 : 0.002));
    if (zoomAt(opts.getZoom() * factor, evt.clientX, evt.clientY, evt.clientX, evt.clientY)) {
      clearTimeout(timer);
      timer = setTimeout(finish, 150);
    } else if (!evt.ctrlKey) return;  // предел — дальше листается страница
    evt.preventDefault();
  }, { passive: false });

  var pinch = null;  // середина и расстояние между пальцами
  function fingers(evt) {
    var a = evt.touches[0], b = evt.touches[1];
    return { x: (a.clientX + b.clientX) / 2, y: (a.clientY + b.clientY) / 2,
      d: Math.max(1, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)) };
  }
  wrap.addEventListener("touchstart", function (evt) {
    if (evt.touches.length !== 2 || (enabled && !enabled())) return;
    pinch = fingers(evt);
    if (evt.cancelable) evt.preventDefault();
  }, { passive: false });
  wrap.addEventListener("touchmove", function (evt) {
    if (!pinch || evt.touches.length < 2) return;
    if (evt.cancelable) evt.preventDefault();
    var now = fingers(evt);
    zoomAt(opts.getZoom() * now.d / pinch.d, pinch.x, pinch.y, now.x, now.y);
    pinch = now;
  }, { passive: false });
  function pinchEnd(evt) {
    if (!pinch || evt.touches.length > 1) return;
    pinch = null;
    finish();
  }
  wrap.addEventListener("touchend", pinchEnd);
  wrap.addEventListener("touchcancel", pinchEnd);
};
