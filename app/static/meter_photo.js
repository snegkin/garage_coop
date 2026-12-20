/* Окно «Показания по фото» (meter_photos/_dialog.html). Открывается по любой
 * ссылке на /electricity/photo/ (?target=g5|c3 или ?garage_id=5 — счётчик уже
 * известен), а также по адресу с #meter-photo[=g5] — туда ведёт сам
 * /electricity/photo/, если ссылку открыли отдельно.
 * Ход: загрузка → распознавание → готово → проверка и ввод показаний. После
 * закрытия окна содержимое страницы, где есть показания ([data-readings]),
 * перечитывается с сервера. */
(function () {
  var BASE = document.currentScript.getAttribute("data-base");
  var holder = null;

  function start(dialog, target) {
    var $ = function (id) { return dialog.querySelector("#" + id); };
    var app = $("mpApp"), state = { changed: false, stop: function () {} };
    if (!app) return state;
    var T = JSON.parse($("mpTexts").textContent);
    var csrf = document.querySelector('meta[name="csrf-token"]');
    var headers = { "X-Requested-With": "XMLHttpRequest" };
    if (csrf) headers["X-CSRFToken"] = csrf.content;
    var tpl = $("mpCardTpl"), cards = [], queue = [], total = 0, number = 0, current = null, xhr = null, closed = false;

    function show(el, on) { el.hidden = !on; }
    function fmtDate(iso) { var p = iso.split("-"); return p[2] + "." + p[1] + "." + p[0]; }

    // Счётчик известен заранее — искать его по номеру не нужно.
    var option = target && Array.prototype.filter.call(tpl.content.querySelectorAll(".mp-target option"), function (o) { return o.value === target; })[0];
    if (option) {
      $("mpFor").textContent = option.textContent;
      show($("mpFor"), true);
      show($("mpHelpAny"), false);
      $("mpFiles").multiple = false;
    } else target = "";

    // --- ход загрузки
    var STEPS = ["upload", "ocr", "ready"];
    function setStep(step, failed) {  // всё до step — сделано, сам step — идёт (ready — сразу готов)
      var at = STEPS.indexOf(step);
      STEPS.forEach(function (code, i) {
        var li = app.querySelector('[data-step="' + code + '"]');
        var done = i < at || step === "ready";
        li.className = done ? "text-success" : i === at ? (failed ? "text-danger" : "") : "text-muted";
        li.querySelector(".mp-step-icon").innerHTML = done ? '<i class="bi bi-check-lg"></i>'
          : i > at ? '<i class="bi bi-circle"></i>' : failed ? '<i class="bi bi-x-lg"></i>'
          : '<span class="spinner-border spinner-border-sm"></span>';
        li.querySelector(".mp-step-note").textContent = i === at && step === "ocr" && !failed ? T.ocrNote : "";
      });
    }
    function next() {
      current = queue.shift() || null;
      if (!current) { xhr = null; total = number = 0; refresh(); return; }
      number += 1;
      send();
    }
    function send() {
      var file = current, step = "upload", form = new FormData();
      form.append("photo", file);
      if (target) form.append("target", target);
      $("mpCount").textContent = T.count.replace("{n}", number).replace("{total}", total);
      show($("mpCount"), total > 1);
      show($("mpError"), false); show($("mpRetry"), false); show($("mpProgress"), true);
      setStep(step);
      refresh();
      xhr = new XMLHttpRequest();
      xhr.open("POST", app.getAttribute("data-recognize"));
      for (var k in headers) xhr.setRequestHeader(k, headers[k]);
      xhr.upload.onprogress = function (e) {
        if (e.lengthComputable && step === "upload") app.querySelector('[data-step="upload"] .mp-step-note').textContent = Math.round(e.loaded / e.total * 100) + " %";
      };
      xhr.upload.onload = function () { step = "ocr"; setStep(step); };
      function fail(message) {
        if (closed) return;
        setStep(step, true);
        $("mpError").textContent = message || T.failed;
        show($("mpError"), true); show($("mpRetry"), true);
        xhr = null;
        refresh();
      }
      xhr.onerror = function () { fail(); };
      xhr.onload = function () {
        if (closed) return;
        var data = null;
        try { data = JSON.parse(this.responseText); } catch (e) { /* страница ошибки */ }
        if (!data || !data.ok) { fail(data && data.error); return; }
        setStep("ready");
        xhr = null;
        render(makeCard(), data);
        next();
      };
      xhr.send(form);
    }
    function enqueue(input) {
      var files = Array.prototype.slice.call(input.files || []);
      input.value = "";
      if (!files.length) return;
      if (current && !xhr) { current = null; total -= 1; number -= 1; }  // неудавшееся фото заменяют другим
      queue = queue.concat(files); total += files.length;
      if (!current) next();
    }
    $("mpFile").addEventListener("change", function () { enqueue(this); });
    $("mpFiles").addEventListener("change", function () { enqueue(this); });
    $("mpRetry").addEventListener("click", send);

    // --- карточки распознанных фото
    function refresh() {
      var open = cards.filter(function (c) { return !c.done; });
      var sure = open.filter(function (c) { return c.confident; }).length;
      $("mpConfirmAll").textContent = T.confirmAll.replace("{n}", sure);
      show($("mpConfirmAll"), sure > 1);
      // один счётчик — одно фото: кнопки выбора вернутся по «Другое фото»
      show($("mpPick"), !xhr && !(target && open.length));
    }
    function makeCard() {
      var el = tpl.content.firstElementChild.cloneNode(true);
      var card = { el: el, photoId: null, baseline: null, confident: false, done: false, q: function (cls) { return el.querySelector(cls); } };
      card.q(".mp-reading").addEventListener("input", function () { edited(card); });
      card.q(".mp-target").addEventListener("change", function () {
        var value = this.value;
        fetch(app.getAttribute("data-base") + card.photoId + "/analyze?target=" + encodeURIComponent(value), { headers: headers, credentials: "same-origin" })
          .then(function (r) { return r.json(); })
          .then(function (data) { if (data.ok && card.q(".mp-target").value === value) render(card, data); })
          .catch(function () { showError(card, T.failed); });
      });
      card.q(".mp-remove").addEventListener("click", function () {
        el.remove();
        cards = cards.filter(function (c) { return c !== card; });
        if (!cards.length && !current) show($("mpProgress"), false);
        refresh();
      });
      card.q(".mp-form").addEventListener("submit", function (e) {
        e.preventDefault();
        confirmCard(card).then(closeIfFinished);
      });
      $("mpCards").appendChild(el);
      cards.push(card);
      return card;
    }
    function edited(card) { card.confident = false; updateDelta(card); refresh(); }
    function showError(card, message) { card.q(".mp-error").textContent = message || ""; show(card.q(".mp-error"), !!message); }
    function updateDelta(card) {
      var v = parseFloat((card.q(".mp-reading").value || "").replace(",", ".")), el = card.q(".mp-delta");
      if (card.baseline === null || isNaN(v)) { el.textContent = ""; return; }
      var d = v - card.baseline;
      el.textContent = T.consumption + ": " + d.toFixed(1).replace(".", ",") + " " + T.kwh;
      el.className = "small mt-1 mp-delta " + (d < 0 ? "text-danger" : "text-muted");
    }
    function render(card, data) {
      var q = card.q;
      card.photoId = data.photo_id;
      card.baseline = data.baseline !== null ? parseFloat(data.baseline) : null;
      showError(card, "");
      q(".mp-photo").src = data.photo_url;
      q(".mp-photo-link").href = data.photo_url;
      q(".mp-target").value = data.target || "";
      var st = q(".mp-status");
      st.textContent = data.meter_status === "matched" ? "✓ " + T.matched : data.meter_status === "similar" ? "≈ " + T.similar : "";
      st.className = "small mt-1 mp-status " + (data.meter_status === "matched" ? "text-success" : "text-warning-emphasis");
      q(".mp-baseline").textContent = !data.target ? "" : data.baseline === null ? T.noPrevious
        : T.previous + ": " + data.baseline.replace(".", ",") + (data.baseline_date ? " (" + fmtDate(data.baseline_date) + ")" : "");
      var w = q(".mp-warnings"); w.innerHTML = "";
      (data.warnings || []).forEach(function (text) { var li = document.createElement("li"); li.textContent = text; w.appendChild(li); });
      var opts = q(".mp-options"); opts.innerHTML = "";
      (data.options || []).forEach(function (o) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "btn btn-sm " + (o.warnings.length ? "btn-outline-secondary" : "btn-outline-primary");
        b.textContent = o.value.replace(".", ",") + (o.tenths ? " (" + T.tenths + ")" : "") + (o.warnings.length ? " — " + o.warnings.join(", ") : "");
        b.addEventListener("click", function () { q(".mp-reading").value = o.value.replace(".", ","); edited(card); });
        opts.appendChild(b);
      });
      var reading = q(".mp-reading");
      if (data.suggestion !== null || !reading.value) reading.value = data.suggestion !== null ? data.suggestion.replace(".", ",") : "";
      var date = q(".mp-date");
      if (date && data.reading_date) date.value = data.reading_date;
      q(".mp-found").textContent = data.found_text || "—";
      // «Уверенное» — номер на фото совпал полностью, показания предложены без
      // замечаний: такие можно внести все разом одной кнопкой.
      card.confident = data.meter_status === "matched" && data.suggestion !== null && !(data.warnings || []).length;
      updateDelta(card);
      refresh();
    }
    function confirmCard(card) {
      var btn = card.q(".mp-confirm");
      showError(card, "");
      btn.disabled = true;
      return fetch(app.getAttribute("data-base") + card.photoId + "/confirm",
        { method: "POST", body: new FormData(card.q(".mp-form")), headers: headers, credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok) { card.confident = false; showError(card, data.error || T.failed); return; }
          card.done = state.changed = true;
          card.message = data.message;
          show(card.q(".mp-form"), false);
          card.q(".mp-done-text").textContent = data.message;
          show(card.q(".mp-done"), true);
        })
        .catch(function () { showError(card, T.failed); })
        .finally(function () { btn.disabled = false; refresh(); });
    }
    // Счётчик был выбран заранее и показания внесены — окно больше не нужно;
    // на обходе (счётчик по номеру) остаётся открытым для следующего фото.
    function closeIfFinished() {
      var last = cards[cards.length - 1];
      if (!target || current || !last || cards.some(function (c) { return !c.done; })) return;
      bootstrap.Modal.getOrCreateInstance(holder).hide();
      if (window.siteToast) siteToast(last.message, "success");
    }
    $("mpConfirmAll").addEventListener("click", function () {
      var btn = this; btn.disabled = true;
      cards.filter(function (c) { return c.confident && !c.done; })
        .reduce(function (p, c) { return p.then(function () { return confirmCard(c); }); }, Promise.resolve())
        .finally(function () { btn.disabled = false; closeIfFinished(); });
    });
    state.stop = function () { closed = true; queue = []; if (xhr) xhr.abort(); };
    return state;
  }

  var opening = false;
  function open(target, fallbackUrl) {
    if (opening || (holder && holder.classList.contains("show"))) return;
    opening = true;
    var menu = document.getElementById("nav"), panel = menu && bootstrap.Offcanvas.getInstance(menu);
    if (panel) panel.hide();
    fetch(BASE + "dialog", { headers: { "X-Requested-With": "XMLHttpRequest" }, credentials: "same-origin", cache: "no-store" })
      .then(function (r) { if (!r.ok || r.redirected) throw new Error(r.status); return r.text(); })
      .then(function (html) {
        if (!holder) {
          // вне #mainContent: его содержимое подменяется после внесения показаний
          holder = document.createElement("div");
          holder.className = "modal fade"; holder.id = "meterPhotoModal"; holder.tabIndex = -1;
          holder.setAttribute("data-bs-backdrop", "static");  // случайный щелчок мимо не теряет распознанное
          holder.innerHTML = '<div class="modal-dialog modal-dialog-scrollable modal-fullscreen-sm-down"><div class="modal-content"></div></div>';
          document.body.appendChild(holder);
          holder.addEventListener("hidden.bs.modal", function () {
            var state = holder.__state;
            holder.querySelector(".modal-content").innerHTML = "";
            if (!state) return;
            state.stop();
            holder.__state = null;
            if (state.changed && document.querySelector("#mainContent [data-readings]")) window.refreshMainContent();
          });
        }
        holder.querySelector(".modal-content").innerHTML = html;
        holder.__state = start(holder, target);
        bootstrap.Modal.getOrCreateInstance(holder).show();
      })
      .catch(function () { if (fallbackUrl) location.href = fallbackUrl; })  // например, вышел срок входа
      .finally(function () { opening = false; });
  }

  document.addEventListener("click", function (evt) {
    if (evt.defaultPrevented || evt.button !== 0 || evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
    var a = evt.target.closest && evt.target.closest("a[href]");
    if (!a || a.target || a.pathname !== BASE || a.origin !== location.origin) return;
    evt.preventDefault();
    var q = new URLSearchParams(a.search);
    open(q.get("target") || (q.get("garage_id") ? "g" + q.get("garage_id") : ""), a.href);
  });

  var hash = /^#meter-photo(?:=([gc]\d+))?$/.exec(location.hash);
  if (hash) {
    history.replaceState(history.state, "", location.pathname + location.search);
    document.addEventListener("DOMContentLoaded", function () { open(hash[1] || ""); });
  }
})();
