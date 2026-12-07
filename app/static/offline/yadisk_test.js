/*
 * Проверка связи на территории ГСК (app/yadisk_probe.py): что пропускают
 * белые списки — наш сайт, MAX, Яндекс Диск (API, загрузка, скачивание,
 * удаление), VK, Mail.ru, Авито. Лог прогона — в localStorage, на сайт
 * уходит сам, когда сайт доступен; можно сохранить файлом.
 *
 * Как читать лог: у каждого шага ok, код ответа (status), время (ms) и
 * error. «тайм-аут» — запрос висел (типично для белых списков), «TypeError»
 * сразу — адрес закрыт или Диск не дал ответ странице (CORS). Чтобы их
 * различить, раздел «Доступность адресов» стучится в те же адреса без CORS
 * (mode: no-cors): там ok — адрес открыт, а ошибка в разделе Диска — CORS.
 */
(function () {
  "use strict";
  var LOG_KEY = "coopYadiskProbeRuns";
  var TOKEN_KEY = "coopYadiskProbeToken";
  var MAX_RUNS = 40;
  var STEP_TIMEOUT_MS = 20000;
  var REACH_TIMEOUT_MS = 12000;
  var BIG_BYTES = 256 * 1024;
  var API = "https://cloud-api.yandex.net/v1/disk";
  var REACH = [
    ["наш сайт (без CORS)", location.origin + "/offline/ping"],
    // Все наши домены — один сервер (85.198.64.56), разница только в имени
    // (SNI): на Ростелекоме/Tele2 замечено, что второй уровень открывается,
    // а третий (2./4.автомотолюбитель.рф) — нет. Сравнение в одном прогоне.
    ["домен гм-восход.рф", "https://xn----dtbbg1boax0b.xn--p1ai/offline/ping"],
    ["домен gm-voshod.ru", "https://gm-voshod.ru/offline/ping"],
    ["домен автомотолюбитель.рф", "https://xn--80accnoqddrba8bde6m0a.xn--p1ai/"],
    ["домен 2.автомотолюбитель.рф", "https://2.xn--80accnoqddrba8bde6m0a.xn--p1ai/offline/ping"],
    ["домен 4.автомотолюбитель.рф", "https://4.xn--80accnoqddrba8bde6m0a.xn--p1ai/offline/ping"],
    ["MAX", "https://max.ru/"],
    ["MAX API бота", "https://platform-api2.max.ru/"],
    ["ya.ru", "https://ya.ru/"],
    ["Яндекс Диск (сайт)", "https://disk.yandex.ru/"],
    ["Диск API cloud-api.yandex.net", "https://cloud-api.yandex.net/v1/disk/"],
    ["Яндекс ID oauth.yandex.ru", "https://oauth.yandex.ru/"],
    ["Диск: скачивание downloader.disk.yandex.ru", "https://downloader.disk.yandex.ru/"],
    ["VK", "https://vk.com/"],
    ["Mail.ru", "https://mail.ru/"],
    ["Облако Mail.ru", "https://cloud.mail.ru/"],
    ["Авито", "https://www.avito.ru/"],
    ["Google (для сравнения)", "https://www.google.com/generate_204"],
  ];

  var $ = function (id) { return document.getElementById(id); };
  var current = null;   // идущий или выбранный прогон
  var running = false;

  // ------------------------------------------------------------ хранение
  function lsGet(key, fallback) {
    try { var v = localStorage.getItem(key); return v == null ? fallback : JSON.parse(v); } catch (e) { return fallback; }
  }
  function lsSet(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch (e) { return false; }
  }
  function runs() { return lsGet(LOG_KEY, []); }
  function saveRun(run) {
    var list = runs().filter(function (r) { return r.id !== run.id; });
    list.unshift(run);
    lsSet(LOG_KEY, list.slice(0, MAX_RUNS));
  }
  function token() { return lsGet(TOKEN_KEY, "") || ""; }

  // ------------------------------------------------------------ утилиты
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function localIso(d) {
    d = d || new Date();
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function shown(iso) { return iso ? iso.slice(8, 10) + "." + iso.slice(5, 7) + " " + iso.slice(11, 16) : ""; }
  function host(url) { try { return new URL(url).host; } catch (e) { return ""; } }
  function cleanUrl(url) {
    // в лог — без токенов и подписей в адресе (у ссылок загрузки/скачивания они в query)
    try { var u = new URL(url); return u.origin + u.pathname + (u.search ? "?…" : ""); } catch (e) { return String(url).slice(0, 80); }
  }
  function uid() {
    var b = new Uint8Array(8);
    crypto.getRandomValues(b);
    return Array.prototype.map.call(b, function (x) { return (x + 0x100).toString(16).slice(1); }).join("");
  }

  // Запрос с тайм-аутом; тело читается тут же (иначе зависнуть может и оно).
  // -> {status, ms, type, finalUrl, redirected, body, error, timeout}
  function timed(url, opts, timeoutMs, read) {
    timeoutMs = timeoutMs || STEP_TIMEOUT_MS;
    var ctrl = window.AbortController ? new AbortController() : null;
    var timedOut = false;
    var t0 = performance.now();
    var timer = setTimeout(function () { timedOut = true; if (ctrl) ctrl.abort(); }, timeoutMs);
    var o = { cache: "no-store" };
    // Чужим адресам — без Referer: downloader.disk.yandex.ru на запрос с
    // Referer чужого сайта отвечает 403 без CORS-заголовков (защита от
    // встраивания ссылок), и браузер видит это как ошибку CORS.
    if (new URL(url, location.href).origin !== location.origin) o.referrerPolicy = "no-referrer";
    for (var k in (opts || {})) o[k] = opts[k];
    if (ctrl) o.signal = ctrl.signal;
    function ms() { return Math.round(performance.now() - t0); }
    return fetch(url, o).then(function (resp) {
      var r = { status: resp.status, type: resp.type, finalUrl: resp.url, redirected: resp.redirected };
      var body = !read ? Promise.resolve(null)
        : read === "json" ? resp.json().catch(function () { return null; })
        : read === "bytes" ? resp.arrayBuffer().then(function (b) { return new Uint8Array(b); })
        : resp.text();
      return body.then(function (b) { r.body = b; r.ms = ms(); return r; });
    }).catch(function (err) {
      return { error: timedOut ? "тайм-аут " + Math.round(timeoutMs / 1000) + " с (запрос висит)"
        : ((err && err.name) || "Error") + ": " + ((err && err.message) || err), timeout: timedOut, ms: ms() };
    }).finally(function () { clearTimeout(timer); });
  }

  // ------------------------------------------------------------ прогон
  function env() {
    var c = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    return {
      userAgent: navigator.userAgent, onLine: navigator.onLine, language: navigator.language,
      standalone: !!(window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) || !!navigator.standalone,
      serviceWorker: !!(navigator.serviceWorker && navigator.serviceWorker.controller),
      connection: c ? { type: c.type, effectiveType: c.effectiveType, downlink: c.downlink, rtt: c.rtt, saveData: c.saveData } : null,
      screen: screen.width + "x" + screen.height, tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    };
  }

  function geo() {
    if (!$("ydGeo").checked || !navigator.geolocation) return Promise.resolve(null);
    return new Promise(function (resolve) {
      navigator.geolocation.getCurrentPosition(function (p) {
        resolve({ lat: +p.coords.latitude.toFixed(6), lon: +p.coords.longitude.toFixed(6), accuracy: Math.round(p.coords.accuracy) });
      }, function (e) { resolve({ error: e.message || String(e.code) }); }, { enableHighAccuracy: true, timeout: 15000, maximumAge: 60000 });
    });
  }

  function step(group, title, method, url, res, ok, detail) {
    var s = { group: group, title: title, method: method, url: url ? cleanUrl(url) : null, host: url ? host(url) : null,
      ok: ok, status: res ? res.status : null, ms: res ? res.ms : null, error: res && res.error ? res.error : null,
      detail: detail || null, at: localIso() };
    if (res && res.finalUrl && host(res.finalUrl) && host(res.finalUrl) !== s.host) s.final_host = host(res.finalUrl);
    if (res && res.redirected) s.redirected = true;
    current.steps.push(s);
    saveRun(current);
    renderRun(current);
    return s;
  }
  function skip(group, title, why) { return step(group, title, null, null, null, null, why); }

  function api(path, opts, read) {
    var o = { method: "GET", headers: { Authorization: "OAuth " + token(), Accept: "application/json" } };
    for (var k in (opts || {})) o[k] = opts[k];
    return timed(API + path, o, STEP_TIMEOUT_MS, read || "json");
  }
  function apiDetail(r) {
    if (!r || !r.body) return null;
    return r.body.error ? r.body.error + (r.body.description ? ": " + r.body.description : "") : null;
  }

  function randomBytes(n) {
    var b = new Uint8Array(n);
    for (var i = 0; i < n; i += 65536) crypto.getRandomValues(b.subarray(i, Math.min(n, i + 65536)));
    return b;
  }
  function sameBytes(a, b) {
    if (!a || !b || a.length !== b.length) return false;
    for (var i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
    return true;
  }

  // Запрос оборвался сразу (Failed to fetch): сеть или CORS? Повторяем
  // тот же адрес без чтения ответа (no-cors, GET) — прошёл, значит хост
  // доступен, а браузер не дал странице прочитать ответ (нет CORS у Диска
  // для этого адреса); не прошёл — хост закрыт (белые списки) или сбой.
  function diagnose(group, label, url, r) {
    if (!r || !r.error || r.timeout) return Promise.resolve();
    return timed(url, { method: "GET", mode: "no-cors", credentials: "omit" }, REACH_TIMEOUT_MS).then(function (d) {
      step(group, label + ": разбор ошибки (no-cors)", "GET", url, d, null,
        d.error ? "хост не отвечает и без CORS — сеть/белые списки" : "хост доступен — ответ не дал прочитать CORS");
    });
  }

  // Загрузить на Диск: ссылка для загрузки -> PUT по ней. -> ok
  function uploadFile(group, label, path, body) {
    return api("/resources/upload?path=" + encodeURIComponent(path) + "&overwrite=true").then(function (r) {
      var href = r.body && r.body.href;
      step(group, label + ": ссылка для загрузки", "GET", API + "/resources/upload", r, !!href,
        href ? "загрузка на " + host(href) : apiDetail(r));
      if (!href) return false;
      return timed(href, { method: "PUT", body: body }, 60000).then(function (p) {
        var ok = p.status === 201 || p.status === 202;
        step(group, label + ": загрузка " + (body.length || body.size) + " байт", "PUT", href, p, ok);
        return diagnose(group, label + ": загрузка", href, p).then(function () { return ok; });
      });
    });
  }

  function downloadFile(group, label, path, expect) {
    return api("/resources/download?path=" + encodeURIComponent(path)).then(function (r) {
      var href = r.body && r.body.href;
      step(group, label + ": ссылка для скачивания", "GET", API + "/resources/download", r, !!href,
        href ? "скачивание с " + host(href) : apiDetail(r));
      if (!href) return false;
      return timed(href, { method: "GET" }, 60000, "bytes").then(function (d) {
        var ok = d.status === 200 && sameBytes(d.body, expect);
        step(group, label + ": скачивание", "GET", href, d, ok,
          d.body ? d.body.length + " байт" + (ok ? ", совпало" : ", НЕ совпало с загруженным") : null);
        return diagnose(group, label + ": скачивание", href, d).then(function () { return ok; });
      });
    });
  }

  function runDisk(id) {
    var G = "Яндекс Диск";
    return timed(API + "/", { method: "GET", headers: { Accept: "application/json" } }).then(function (r) {
      // без токена Диск отвечает 401 — значит, достучались и CORS пропустил
      step(G, "API без токена (ждём 401)", "GET", API + "/", r, r.status === 401 || r.status === 200);
      if (!token()) { skip(G, "Остальные шаги Диска", "токен не задан"); return; }
      // Сведения о Диске (GET /v1/disk/) токену «только папка приложения»
      // не положены (403, нужно право disk.info) — токен проверяем
      // созданием своей папки: 201 — создана, 409 — уже есть.
      return api("/resources?path=" + encodeURIComponent("app:/probe"), { method: "PUT" }).then(function (r3) {
        var tokenOk = r3.status === 201 || r3.status === 409;
        step(G, "API с токеном: папка app:/probe", "PUT", API + "/resources", r3, tokenOk,
          r3.status === 409 ? "уже есть" : apiDetail(r3));
        if (!tokenOk) { skip(G, "Остальные шаги Диска", "токен не принят"); return; }
        var small = new TextEncoder().encode("Проверка связи " + id + " " + localIso() + "\n" + "x".repeat(900));
        var big = randomBytes(BIG_BYTES);
        var pSmall = "app:/probe/" + id + "-small.txt", pBig = "app:/probe/" + id + "-big.bin";
        var upSmall, upBig;
        return uploadFile(G, "маленький файл", pSmall, small).then(function (ok) {
          upSmall = ok;
          return uploadFile(G, "файл 256 КБ", pBig, big);
        }).then(function (ok) {
          upBig = ok;
          if (!upSmall) return;
          return api("/resources?path=" + encodeURIComponent(pSmall) + "&fields=size,md5,modified").then(function (m) {
            step(G, "сведения о файле", "GET", API + "/resources", m, m.status === 200,
              m.body && m.body.size != null ? m.body.size + " байт, изменён " + m.body.modified : apiDetail(m));
          });
        }).then(function () {
          return upSmall ? downloadFile(G, "маленький файл", pSmall, small) : null;
        }).then(function () {
          return upBig ? downloadFile(G, "файл 256 КБ", pBig, big) : null;
        }).then(function () {
          var dels = [];
          if (upSmall) dels.push(pSmall);
          if (upBig) dels.push(pBig);
          return dels.reduce(function (chain, p) {
            return chain.then(function () {
              return api("/resources?path=" + encodeURIComponent(p) + "&permanently=true", { method: "DELETE" }, "text").then(function (d) {
                step(G, "удаление " + p.split("-").pop(), "DELETE", API + "/resources", d, d.status === 204 || d.status === 202);
              });
            });
          }, Promise.resolve());
        });
      });
    });
  }

  function runReach() {
    var G = "Доступность адресов";
    // Параллельно: при белых списках закрытые адреса висят до тайм-аута.
    return Promise.all(REACH.map(function (t) {
      return timed(t[1], { method: "HEAD", mode: "no-cors", credentials: "omit" }, REACH_TIMEOUT_MS).then(function (r) {
        return { t: t, r: r };
      });
    })).then(function (list) {
      list.forEach(function (x) { step(G, x.t[0], "HEAD", x.t[1], x.r, !x.r.error, x.r.error ? null : "открыт"); });
    });
  }

  function run() {
    if (running) return;
    running = true;
    $("ydRun").disabled = true;
    $("ydRun").innerHTML = '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span> Проверяю…';
    var id = uid();
    current = { id: id, started_at: localIso(), where: $("ydWhere").value.trim(), operator: $("ydOperator").value.trim(),
      token_set: !!token(), env: env(), steps: [], uploaded: false };
    lsSet("coopYadiskProbeWhere", { where: current.where, operator: current.operator, geo: $("ydGeo").checked });
    saveRun(current);
    renderRun(current);
    geo().then(function (g) {
      current.geo = g;
      return timed("/offline/ping", { method: "GET" }, 8000);
    }).then(function (r) {
      step("Наш сайт", "сайт отвечает (/offline/ping)", "GET", location.origin + "/offline/ping", r, r.status === 204);
      return runReach();
    }).then(function () {
      return runDisk(id);
    }).catch(function (e) {
      skip("Ошибка страницы", "прогон прерван", String(e && e.message || e));
    }).then(function () {
      current.finished_at = localIso();
      saveRun(current);
      // Копия лога на Диск — если Диск работает, лог не потеряется и без сайта.
      if (!token()) return;
      var body = new TextEncoder().encode(JSON.stringify(current, null, 1));
      // Папку — заранее: в несуществующую Диск не загружает (409).
      return api("/resources?path=" + encodeURIComponent("app:/probe-logs"), { method: "PUT" }).then(function () {
        return uploadFile("Лог", "лог прогона на Диск", "app:/probe-logs/" + current.started_at.replace(/\D/g, "") + "-" + id + ".json", body);
      });
    }).then(function () {
      current.finished_at = localIso();
      saveRun(current);
      renderRun(current);
      return uploadPending(true);
    }).finally(function () {
      running = false;
      $("ydRun").disabled = false;
      $("ydRun").textContent = "Проверить ещё раз";
      renderRuns();
    });
  }

  // ------------------------------------------------------------ лог на сайт
  function uploadPending(quiet) {
    var pending = runs().filter(function (r) { return !r.uploaded && r.finished_at; });
    if (!pending.length) { if (!quiet) note("Все прогоны уже на сайте.", "secondary"); return Promise.resolve(); }
    return timed("/offline/csrf", { credentials: "same-origin" }, 8000, "json").then(function (c) {
      if (c.status === 401) { if (!quiet) note("Чтобы отправить логи, войдите на сайт.", "warning"); return; }
      if (!c.body || !c.body.token) { if (!quiet) note("Сайт недоступен — логи остались на телефоне, отправятся позже.", "secondary"); return; }
      return pending.reduce(function (chain, r) {
        return chain.then(function () {
          var copy = {}; for (var k in r) if (k !== "uploaded") copy[k] = r[k];
          return timed("/offline/yadisk-test/log", { method: "POST", credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-CSRFToken": c.body.token }, body: JSON.stringify(copy) }, 20000, "json")
            .then(function (resp) {
              if (resp.status === 200) { r.uploaded = true; saveRun(r); }
            });
        });
      }, Promise.resolve()).then(function () {
        var left = runs().filter(function (r) { return !r.uploaded && r.finished_at; }).length;
        if (!quiet || !left) note(left ? "Не все логи ушли на сайт (" + left + ") — попробуйте позже." : "Логи отправлены на сайт.", left ? "warning" : "success");
        renderRuns();
      });
    });
  }

  function shareLog() {
    var list = runs();
    if (!list.length) { note("Логов пока нет.", "secondary"); return; }
    var name = "proverka-svyazi-" + localIso().replace(/\D/g, "").slice(0, 12) + ".json";
    var file = new File([JSON.stringify(list, null, 1)], name, { type: "application/json" });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      navigator.share({ files: [file], title: name }).catch(function () {});
      return;
    }
    var a = document.createElement("a");
    a.href = URL.createObjectURL(file);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 60000);
  }

  // ------------------------------------------------------------ экран
  function note(text, kind) {
    $("ydNote").innerHTML = '<div class="alert alert-' + kind + ' py-2 small">' + esc(text) + "</div>";
    setTimeout(function () { $("ydNote").innerHTML = ""; }, 8000);
  }

  // «работает / проверено»: пропущенные шаги (ok === null) не считаем
  function score(r) {
    var done = r.steps.filter(function (s) { return s.ok !== null; });
    return done.filter(function (s) { return s.ok; }).length + " / " + done.length;
  }

  function icon(ok) {
    if (ok === true) return '<i class="bi bi-check-circle-fill text-success" aria-label="работает"></i>';
    if (ok === false) return '<i class="bi bi-x-circle-fill text-danger" aria-label="не работает"></i>';
    return '<i class="bi bi-dash-circle text-body-secondary" aria-label="пропущено"></i>';
  }

  function renderRun(r) {
    var html = '<div class="card mb-3"><div class="card-header d-flex justify-content-between gap-2"><span>' +
      esc(shown(r.started_at)) + (r.where ? " · " + esc(r.where) : "") + (r.operator ? " · " + esc(r.operator) : "") + "</span>" +
      '<span class="text-nowrap">' + score(r) + "</span></div>" +
      '<ul class="list-group list-group-flush">';
    var group = null;
    r.steps.forEach(function (s) {
      if (s.group !== group) {
        group = s.group;
        html += '<li class="list-group-item bg-body-tertiary small fw-semibold py-1">' + esc(group) + "</li>";
      }
      var extra = [s.status != null ? "код " + s.status : "", s.ms != null ? s.ms + " мс" : "", s.final_host ? "→ " + s.final_host : ""].filter(Boolean).join(", ");
      html += '<li class="list-group-item yd-step"><div class="d-flex gap-2"><span>' + icon(s.ok) + "</span><div class='flex-grow-1'>" +
        esc(s.title) + (extra ? ' <span class="text-body-secondary small">' + esc(extra) + "</span>" : "") +
        (s.error ? '<div class="yd-detail text-danger">' + esc(s.error) + "</div>" : "") +
        (s.detail ? '<div class="yd-detail text-body-secondary">' + esc(s.detail) + "</div>" : "") + "</div></div></li>";
    });
    if (r.geo && r.geo.lat) html += '<li class="list-group-item small text-body-secondary">координаты ' + r.geo.lat + ", " + r.geo.lon + " (±" + r.geo.accuracy + " м)</li>";
    if (!r.finished_at) html += '<li class="list-group-item small text-body-secondary">идёт проверка…</li>';
    $("ydCurrent").innerHTML = html + "</ul></div>";
  }

  function renderRuns() {
    var list = runs();
    $("ydSaved").textContent = list.length ? "логов: " + list.length : "";
    $("ydRuns").innerHTML = list.length ? list.map(function (r) {
      return '<button type="button" class="list-group-item list-group-item-action d-flex justify-content-between gap-2" data-run="' + esc(r.id) + '">' +
        "<span>" + esc(shown(r.started_at)) + (r.where ? " · " + esc(r.where) : "") + (r.operator ? " · " + esc(r.operator) : "") + "</span>" +
        '<span class="text-nowrap small">' + score(r) + " " +
        (r.uploaded ? '<i class="bi bi-cloud-check" title="на сайте"></i>' : '<i class="bi bi-phone" title="только на телефоне"></i>') + "</span></button>";
    }).join("") : '<div class="text-body-secondary small">Прогонов ещё не было.</div>';
  }

  function renderToken() {
    $("ydTokenState").textContent = token() ? "— сохранён" : "— не задан";
  }

  // ------------------------------------------------------------ начало
  // Прогон, оборванный закрытием страницы, — помечаем, чтобы он тоже ушёл на сайт.
  runs().forEach(function (r) {
    if (!r.finished_at) { r.finished_at = localIso(); r.interrupted = true; saveRun(r); }
  });
  var last = lsGet("coopYadiskProbeWhere", null);
  if (last) {
    $("ydWhere").value = last.where || "";
    $("ydOperator").value = last.operator || "";
    $("ydGeo").checked = !!last.geo;
  }
  renderToken();
  renderRuns();
  $("ydRun").addEventListener("click", run);
  $("ydTokenSave").addEventListener("click", function () {
    var t = $("ydToken").value.trim().replace(/^OAuth\s+/i, "");
    if (!t) return;
    lsSet(TOKEN_KEY, t);
    $("ydToken").value = "";
    renderToken();
    note("Токен сохранён на телефоне.", "success");
  });
  $("ydTokenClear").addEventListener("click", function () { lsSet(TOKEN_KEY, ""); renderToken(); });
  $("ydShare").addEventListener("click", shareLog);
  $("ydUpload").addEventListener("click", function () { uploadPending(false); });
  $("ydClear").addEventListener("click", function () {
    var unsent = runs().filter(function (r) { return !r.uploaded; }).length;
    if (!window.confirm(unsent ? "Не отправленных на сайт логов: " + unsent + ". Стереть все логи с телефона?" : "Стереть логи с телефона?")) return;
    lsSet(LOG_KEY, []);
    $("ydCurrent").innerHTML = "";
    renderRuns();
  });
  $("ydRuns").addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-run]");
    if (!b) return;
    var r = runs().filter(function (x) { return x.id === b.getAttribute("data-run"); })[0];
    if (r) { renderRun(r); window.scrollTo(0, 0); }
  });
  // Открыли с сетью — тихо отправим то, что накопилось.
  uploadPending(true);
})();
