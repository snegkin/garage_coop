// Вставка картинки из буфера обмена (Ctrl+V, скриншот):
//  - в поле текста с data-paste-image="#input" (вики, новости, форум,
//    объявления) — картинка отдаётся этому <input type="file">, дальше
//    работает его обычный обработчик change (загрузка и ![](url) в текст);
//  - в любой другой форме — в её поле выбора файла, если оно одно видимое и
//    принимает картинки (или то, на котором стоит фокус).
// Чат вставляет картинку сам (initChatWidget в base.html) — ему нужна только
// clipboardImage().
(function () {
  var EXT = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif" };

  // -> File или null. Есть обычный текст — вставляют текст: Word и Excel
  // кладут в буфер рядом с ним ещё и его снимок.
  window.clipboardImage = function (dt) {
    if (!dt || (dt.getData("text/plain") || "").trim()) return null;
    var file = Array.prototype.find.call(dt.files || [], function (f) { return EXT[f.type]; });
    if (!file) return null;
    // У скриншотов имя всегда image.png — даём различимое.
    var d = new Date();
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    var name = "screenshot-" + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) + "-" +
      p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + "." + EXT[file.type];
    return new File([file], /^image\.\w+$/.test(file.name) || !file.name ? name : file.name, { type: file.type });
  };

  function acceptsImage(input, file) {
    if (input.disabled) return false;
    var accept = (input.getAttribute("accept") || "").toLowerCase();
    if (!accept.trim()) return true;
    var ext = "." + EXT[file.type];
    return accept.split(",").some(function (a) {
      a = a.trim();
      return a === "image/*" || a === file.type || a === ext;
    });
  }

  function put(input, file) {
    var dt = new DataTransfer();
    if (input.multiple) Array.prototype.forEach.call(input.files, function (f) { dt.items.add(f); });
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  document.addEventListener("paste", function (e) {
    var target = e.target;
    if (e.defaultPrevented || !target || !target.closest || target.isContentEditable) return;
    var file = window.clipboardImage(e.clipboardData);
    if (!file) return;
    var input = null;
    var own = target.getAttribute("data-paste-image");
    if (own) {
      input = document.querySelector(own);
    } else if (target.matches('input[type="file"]')) {
      input = target;
    } else {
      var form = target.closest("form");
      var inputs = form ? Array.prototype.filter.call(form.querySelectorAll('input[type="file"]'), function (i) {
        return i.offsetParent !== null && acceptsImage(i, file);
      }) : [];
      if (inputs.length === 1) input = inputs[0];
    }
    if (!input || !acceptsImage(input, file)) return;
    e.preventDefault();
    put(input, file);
  });
})();
