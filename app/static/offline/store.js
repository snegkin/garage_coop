/*
 * Оффлайн-режим правления: слепок базы (app/offline.py) и очередь записей,
 * сделанных без сети (app/offline_sync.py), — хранение в IndexedDB и обмен
 * с сервером. Подключается в base.html (для правления — фоновое обновление
 * при открытии страниц сайта) и на оффлайн-странице /offline/.
 *
 * window.coopOffline:
 *   load()            → Promise<{etag, fetchedAt, data} | null>
 *   refresh({force})  → Promise<"updated" | "unchanged" | "skipped" | "login" | "denied" | "failed">
 *                       сначала отправляет очередь, потом обновляет слепок
 *   wipe()            → Promise — стереть слепок и картинки (выход из системы);
 *                       НЕотправленные записи остаются — в них может быть
 *                       принятая наличными оплата
 *   isExpired(record) → слепок старше MAX_AGE_DAYS — не показывать
 *   mediaStatus()     → Promise<{total, saved}> — сколько картинок слепка уже на телефоне
 *   queueAdd(kind, payload, photoBlob) → Promise<entry>
 *   queueList()       → Promise<entry[]> (по порядку записи)
 *   queueRemove(uuid) → Promise — удалить НЕотправленную запись (ошиблись)
 *   sendQueue()       → Promise<{sent, result}> — отправить неотправленное
 *   nextReceipt(user) → Promise<"<id пользователя>-<номер>"> — номер квитанции
 *   exportQueue()     → Promise<{file, count}> — неотправленное файлом для бота
 *                       MAX (app/offline_transfer.py), зашифровано ключом из слепка
 *   markExported(uuids) → Promise — отметить отправленными через MAX (ждём ответ)
 *   importReply(file) → Promise<{results, snapshot}> — файл ответа бота: итоги
 *                       записей и свежий слепок
 *
 * Запись очереди: {uuid, kind, payload, captured_at, seq, photo (Blob),
 * state: "local" | "sent", result: {status, message}, sent_at, max_sent_at}.
 * max_sent_at — файл с записью ушёл боту MAX, ответа ещё нет: запись
 * остаётся «local» (отправится и на сайт — сервер вернёт прежний итог). После
 * отправки фото и паспортные данные из записи стираются, сама она хранится
 * ещё SENT_KEEP_DAYS для просмотра итога.
 *
 * Картинки (data.media: фото гаражей уменьшенными копиями, подложка схемы,
 * фото оборудования, картинки вики)
 * качаются после каждой проверки слепка в Cache Storage (MEDIA_CACHE) —
 * только недостающие; лишние (удалённые на сайте) убираются. Отдаёт их
 * оттуда service worker (main.py) — и на оффлайн-странице, и на сайте.
 */
(function () {
  "use strict";
  var DB_NAME = "coop-offline";
  var DB_VERSION = 2;
  var KV = "kv";
  var QUEUE = "queue";
  var KEY = "snapshot";
  var SNAPSHOT_URL = "/offline/snapshot.json";
  var SNAPSHOT_FORMAT = 3;          // app/offline.py: SNAPSHOT_FORMAT
  var MEDIA_CACHE = "coop-media";   // main.py: MEDIA_CACHE (не «coop-offline-…» — тот чистит worker при обновлении)
  var MEDIA_PARALLEL = 3;
  var CHECK_INTERVAL_MS = 10 * 60 * 1000;
  var FETCH_TIMEOUT_MS = 20000;     // при белых списках запрос может просто висеть
  var SEND_TIMEOUT_MS = 120000;     // отправка с фото — дольше
  var MAX_AGE_DAYS = 30;
  var SENT_KEEP_DAYS = 14;
  var CHECKED_AT_KEY = "coopOfflineCheckedAt";
  var SECRET_FIELDS = ["passport_series", "passport_number", "passport_issue_date", "birth_date",
    "registration_address", "residence_address"];

  function openDb() {
    return new Promise(function (resolve, reject) {
      if (!("indexedDB" in window)) { reject(new Error("no indexedDB")); return; }
      var req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(KV)) db.createObjectStore(KV);
        if (!db.objectStoreNames.contains(QUEUE)) db.createObjectStore(QUEUE, { keyPath: "uuid" });
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
    });
  }

  // Транзакция по хранилищу name: fn(store) может вернуть IDBRequest — его
  // результат и вернётся после завершения транзакции.
  function tx(name, mode, fn) {
    return openDb().then(function (db) {
      return new Promise(function (resolve, reject) {
        var t = db.transaction(name, mode);
        var req;
        t.oncomplete = function () { db.close(); resolve(req && "result" in req ? req.result : undefined); };
        t.onerror = t.onabort = function () { db.close(); reject(t.error); };
        req = fn(t.objectStore(name));
      });
    });
  }

  function kvGet(key) { return tx(KV, "readonly", function (s) { return s.get(key); }); }
  function kvPut(key, value) { return tx(KV, "readwrite", function (s) { s.put(value, key); }); }

  function load() {
    return kvGet(KEY).then(function (rec) {
      if (rec && (!rec.data || rec.data.format !== SNAPSHOT_FORMAT)) return null;
      return rec || null;
    }).catch(function () { return null; });
  }

  function save(rec) { return kvPut(KEY, rec); }

  // Слепок и картинки — стереть; неотправленные записи — оставить.
  function wipe() {
    try { localStorage.removeItem(CHECKED_AT_KEY); } catch (e) {}
    var media = ("caches" in window) ? caches.delete(MEDIA_CACHE).catch(function () {}) : Promise.resolve();
    return media.then(function () {
      return tx(KV, "readwrite", function (s) { s.delete(KEY); }).catch(function () {});
    }).then(function () {
      return tx(QUEUE, "readwrite", function (s) {
        var req = s.openCursor();
        req.onsuccess = function () {
          var cur = req.result;
          if (!cur) return;
          if (cur.value.state !== "local") cur.delete();
          cur.continue();
        };
      }).catch(function () {});
    });
  }

  function absolute(url) { return new URL(url, location.origin).href; }

  function mediaStatus() {
    return load().then(function (rec) {
      var urls = (rec && rec.data.media) || [];
      if (!urls.length || !("caches" in window)) return { total: urls.length, saved: 0 };
      return caches.open(MEDIA_CACHE).then(function (cache) { return cache.keys(); }).then(function (keys) {
        var have = {};
        keys.forEach(function (r) { have[r.url] = true; });
        return { total: urls.length, saved: urls.filter(function (u) { return have[absolute(u)]; }).length };
      });
    }).catch(function () { return { total: 0, saved: 0 }; });
  }

  // Докачать недостающие картинки слепка и убрать лишние. Ответ годится, только
  // если это сам файл: истекла сессия — сайт отвечает переадресацией на вход.
  function syncMedia(urls) {
    if (!("caches" in window)) return Promise.resolve();
    var want = {};
    urls.forEach(function (u) { want[absolute(u)] = true; });
    return caches.open(MEDIA_CACHE).then(function (cache) {
      return cache.keys().then(function (keys) {
        var have = {};
        keys.forEach(function (r) {
          if (want[r.url]) have[r.url] = true;
          else cache.delete(r);
        });
        var queue = urls.filter(function (u) { return !have[absolute(u)]; });
        var saved = 0;
        function worker() {
          var url = queue.shift();
          if (!url) return Promise.resolve();
          return fetchWithTimeout(url, { credentials: "same-origin" }).then(function (resp) {
            var type = resp.headers.get("Content-Type") || "";
            if (resp.ok && !resp.redirected && type.indexOf("text/html") !== 0) {
              return cache.put(absolute(url), resp).then(function () { saved += 1; });
            }
          }).catch(function () {}).then(worker);
        }
        var workers = [];
        for (var i = 0; i < MEDIA_PARALLEL; i++) workers.push(worker());
        return Promise.all(workers).then(function () { return saved; });
      });
    }).catch(function () { return 0; });
  }

  function isExpired(rec) {
    if (!rec || !rec.fetchedAt) return true;
    return Date.now() - rec.fetchedAt > MAX_AGE_DAYS * 24 * 3600 * 1000;
  }

  function checkedRecently() {
    try {
      var at = parseInt(localStorage.getItem(CHECKED_AT_KEY) || "0", 10);
      return Date.now() - at < CHECK_INTERVAL_MS;
    } catch (e) { return false; }
  }

  function markChecked() {
    try { localStorage.setItem(CHECKED_AT_KEY, String(Date.now())); } catch (e) {}
  }

  function fetchWithTimeout(url, options, timeoutMs) {
    var ctrl = ("AbortController" in window) ? new AbortController() : null;
    if (ctrl) options.signal = ctrl.signal;
    var timer = setTimeout(function () { if (ctrl) ctrl.abort(); }, timeoutMs || FETCH_TIMEOUT_MS);
    return fetch(url, options).finally(function () { clearTimeout(timer); });
  }

  // ------------------------------------------------------------------ очередь
  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var b = new Uint8Array(16);
    crypto.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
    var h = Array.prototype.map.call(b, function (x) { return (x + 0x100).toString(16).slice(1); }).join("");
    return h.slice(0, 8) + "-" + h.slice(8, 12) + "-" + h.slice(12, 16) + "-" + h.slice(16, 20) + "-" + h.slice(20);
  }

  function localIso(d) {
    var pad = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  function queueList() {
    return tx(QUEUE, "readonly", function (s) { return s.getAll(); }).then(function (list) {
      return (list || []).sort(function (a, b) { return a.seq - b.seq; });
    }).catch(function () { return []; });
  }

  function queuePut(entry) { return tx(QUEUE, "readwrite", function (s) { s.put(entry); }); }

  function queueAdd(kind, payload, photo) {
    var now = new Date();
    var entry = {
      uuid: uuid(), kind: kind, payload: payload, captured_at: localIso(now), seq: now.getTime(),
      photo: photo || null, state: "local", result: null, sent_at: null,
    };
    return queuePut(entry).then(function () {
      if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(function () {});
      return entry;
    });
  }

  function queueRemove(id) {
    return tx(QUEUE, "readwrite", function (s) {
      var req = s.get(id);
      req.onsuccess = function () { if (req.result && req.result.state === "local") s.delete(id); };
    });
  }

  function nextReceipt(user) {
    return kvGet("receiptSeq").then(function (local) {
      var seq = Math.max(local || 0, (user && user.receipt_seq) || 0) + 1;
      return kvPut("receiptSeq", seq).then(function () {
        return (user ? user.id : "0") + "-" + String(seq).padStart(4, "0");
      });
    });
  }

  function cleanupSent(list) {
    var limit = Date.now() - SENT_KEEP_DAYS * 86400000;
    var old = list.filter(function (e) { return e.state === "sent" && e.sent_at && e.sent_at < limit; });
    if (!old.length) return Promise.resolve();
    return tx(QUEUE, "readwrite", function (s) { old.forEach(function (e) { s.delete(e.uuid); }); });
  }

  // Итоги сервера -> записи очереди «отправлено»; фото и паспортные данные
  // стираются. -> сколько записей отмечено.
  function markSent(local, results, receiptSeq) {
    var byId = {};
    (results || []).forEach(function (r) { byId[r.uuid] = r; });
    var done = local.filter(function (e) { return byId[e.uuid]; });
    return tx(QUEUE, "readwrite", function (s) {
      done.forEach(function (e) {
        e.state = "sent";
        e.sent_at = Date.now();
        var r = byId[e.uuid];
        // entity_* — что создала запись (новый гараж/человек): «new:<uuid>» -> id
        e.result = { status: r.status, message: r.message, entity_type: r.entity_type || null, entity_id: r.entity_id || null };
        e.photo = null;
        if (e.payload && e.payload.fields) SECRET_FIELDS.forEach(function (k) { delete e.payload.fields[k]; });
        s.put(e);
      });
    }).then(function () {
      return receiptSeq ? kvGet("receiptSeq").then(function (v) {
        if ((v || 0) < receiptSeq) return kvPut("receiptSeq", receiptSeq);
      }) : null;
    }).then(function () { return done.length; });
  }

  // Отправить неотправленное. result: "nothing" | "sent" | "login" | "denied" | "failed".
  var sending = null;
  function sendQueue() {
    if (sending) return sending;
    sending = queueList().then(function (list) {
      return cleanupSent(list).then(function () {
        var local = list.filter(function (e) { return e.state === "local"; });
        if (!local.length) return { sent: 0, result: "nothing" };
        var waiting = local.length;
        if (navigator.onLine === false) return { sent: 0, result: "failed", waiting: waiting };
        return fetchWithTimeout("/offline/csrf", { credentials: "same-origin", cache: "no-store" }).then(function (resp) {
          if (resp.status === 401 || resp.redirected) return { sent: 0, result: "login" };
          if (!resp.ok) return { sent: 0, result: "failed" };
          return resp.json().then(function (tok) {
            var form = new FormData();
            form.append("entries", JSON.stringify(local.map(function (e) {
              return { uuid: e.uuid, kind: e.kind, captured_at: e.captured_at, payload: e.payload };
            })));
            local.forEach(function (e) { if (e.photo) form.append("photo_" + e.uuid, e.photo, "photo.jpg"); });
            return fetchWithTimeout("/offline/sync", {
              method: "POST", body: form, credentials: "same-origin", headers: { "X-CSRFToken": tok.token },
            }, SEND_TIMEOUT_MS).then(function (resp) {
              if (resp.status === 401) return { sent: 0, result: "login" };
              if (resp.status === 403) return { sent: 0, result: "denied" };
              if (!resp.ok) return { sent: 0, result: "failed" };
              return resp.json().then(function (data) {
                return markSent(local, data.results, data.receipt_seq).then(function (n) {
                  var statuses = {};
                  (data.results || []).forEach(function (r) { statuses[r.status] = (statuses[r.status] || 0) + 1; });
                  return { sent: n, result: "sent", statuses: statuses };
                });
              });
            });
          });
        });
      });
    }).catch(function () { return { sent: 0, result: "failed" }; }).finally(function () { sending = null; });
    return sending;
  }

  // ------------------------------------------------------------------ слепок
  // Обмен с сайтом: отправить записи, проверить слепок, докачать картинки.
  // -> отчёт {result: "updated" | "unchanged" | "skipped" | "failed" | "login"
  // | "denied", send: итог sendQueue, changes: что поменялось (diffSnapshot),
  // media: сколько картинок докачано} — оффлайн-страница показывает его
  // уведомлением.
  function sync(opts) {
    opts = opts || {};
    if (navigator.onLine === false) return Promise.resolve({ result: "failed" });
    return sendQueue().then(function (sent) {
      if (sent.result === "login") return { result: "login", send: sent };
      if (sent.result === "denied") return wipe().then(function () { return { result: "denied", send: sent }; });
      // Отправили записи — слепок мог измениться, проверяем без паузы.
      var force = opts.force || sent.sent > 0;
      if (!force && checkedRecently()) return { result: "skipped", send: sent };
      return fetchSnapshot().then(function (report) { report.send = sent; return report; });
    });
  }
  function refresh(opts) {
    return sync(opts).then(function (report) { return report.result; });
  }

  // Что поменялось в слепке: {garages, readings, persons, accounts, controls,
  // wiki, map} — число изменённых, новых и пропавших; first — данных не было.
  function diffSnapshot(a, b) {
    if (!a) return { first: true };
    function byId(list, strip) {
      var m = {};
      (list || []).forEach(function (x) {
        var copy = x;
        if (strip) { copy = {}; for (var k in x) if (strip.indexOf(k) === -1) copy[k] = x[k]; }
        m[x.id] = JSON.stringify(copy);
      });
      return m;
    }
    function count(listA, listB, strip) {
      var ma = byId(listA, strip), mb = byId(listB, strip), n = 0, id;
      for (id in mb) if (ma[id] !== mb[id]) n += 1;
      for (id in ma) if (!(id in mb)) n += 1;
      return n;
    }
    var readings = 0, ga = {};
    (a.garages || []).forEach(function (g) { ga[g.id] = g.meter ? g.meter.last_reading + "|" + g.meter.last_date : ""; });
    (b.garages || []).forEach(function (g) {
      var now = g.meter ? g.meter.last_reading + "|" + g.meter.last_date : "";
      if (g.meter && g.meter.last_reading != null && ga[g.id] !== now) readings += 1;
    });
    return {
      garages: count(a.garages, b.garages, ["meter"]),
      readings: readings,
      persons: count(a.persons, b.persons),
      accounts: count(a.accounts, b.accounts),
      controls: count(a.control_meters, b.control_meters),
      wiki: count(a.wiki, b.wiki),
      map: JSON.stringify(a.map || null) !== JSON.stringify(b.map || null),
    };
  }

  function fetchSnapshot() {
    return load().then(function (rec) {
      var headers = { "Accept": "application/json" };
      if (rec && rec.etag && !isExpired(rec)) headers["If-None-Match"] = '"' + rec.etag + '"';
      return fetchWithTimeout(SNAPSHOT_URL, { credentials: "same-origin", headers: headers, cache: "no-store" })
        .then(function (resp) {
          // Истекла сессия — данные не трогаем, просим войти; не правление — стираем.
          if (resp.status === 401) return { result: "login" };
          if (resp.status === 403) return wipe().then(function () { return { result: "denied" }; });
          var etag = (resp.headers.get("ETag") || "").replace(/^W\//, "").replace(/"/g, "");
          if (resp.status === 304 && rec) {
            rec.fetchedAt = Date.now();
            return save(rec).then(function () {
              markChecked();
              return syncMedia(rec.data.media || []).then(function (n) { return { result: "unchanged", media: n }; });
            });
          }
          if (!resp.ok) return { result: "failed" };
          return resp.json().then(function (data) {
            var changes = diffSnapshot(rec && rec.data, data);
            return save({ etag: etag, fetchedAt: Date.now(), data: data }).then(function () {
              markChecked();
              // Без этого Safari может стереть данные сайта при нехватке места.
              if (navigator.storage && navigator.storage.persist) {
                navigator.storage.persist().catch(function () {});
              }
              return syncMedia(data.media || []).then(function (n) { return { result: "updated", changes: changes, media: n }; });
            });
          });
        });
    }).catch(function () { return { result: "failed" }; });
  }

  // ------------------------------------------------- обмен файлом через MAX
  // Формат — app/offline_transfer.py: MAGIC + nonce + AES-GCM(gzip(JSON)).
  var MAGIC = "COOPX1";
  var TRANSFER_VERSION = 1;

  function TransferError(message) { this.message = message; }

  function b64ToBytes(b64) {
    var s = atob(b64), a = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) a[i] = s.charCodeAt(i);
    return a;
  }
  function blobToDataUrl(blob) {
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function () { resolve(r.result); };
      r.onerror = function () { reject(r.error); };
      r.readAsDataURL(blob);
    });
  }
  function readBytes(blob) {
    if (blob.arrayBuffer) return blob.arrayBuffer().then(function (b) { return new Uint8Array(b); });
    return new Promise(function (resolve, reject) {
      var r = new FileReader();
      r.onload = function () { resolve(new Uint8Array(r.result)); };
      r.onerror = function () { reject(r.error); };
      r.readAsArrayBuffer(blob);
    });
  }
  function piped(bytes, stream) {
    return new Response(new Blob([bytes]).stream().pipeThrough(stream)).arrayBuffer()
      .then(function (b) { return new Uint8Array(b); });
  }
  function aesKey(b64) {
    if (!window.crypto || !crypto.subtle) throw new TransferError("Браузер не умеет шифровать — обновите его.");
    return crypto.subtle.importKey("raw", b64ToBytes(b64), "AES-GCM", false, ["encrypt", "decrypt"]);
  }
  function magicBytes() { return new TextEncoder().encode(MAGIC); }

  function seal(obj, keyB64) {
    var plain = new TextEncoder().encode(JSON.stringify(obj));
    var packed = window.CompressionStream ? piped(plain, new CompressionStream("gzip")) : Promise.resolve(plain);
    var iv = crypto.getRandomValues(new Uint8Array(12));
    return Promise.all([packed, aesKey(keyB64)]).then(function (r) {
      return crypto.subtle.encrypt({ name: "AES-GCM", iv: iv, additionalData: magicBytes() }, r[1], r[0]);
    }).then(function (ct) {
      var head = magicBytes();
      var out = new Uint8Array(head.length + iv.length + ct.byteLength);
      out.set(head, 0); out.set(iv, head.length); out.set(new Uint8Array(ct), head.length + iv.length);
      return out;
    });
  }

  function unseal(bytes, keyB64) {
    var head = magicBytes();
    for (var i = 0; i < head.length; i++) {
      if (bytes[i] !== head[i]) return Promise.reject(new TransferError("Это не файл ответа бота."));
    }
    var iv = bytes.slice(head.length, head.length + 12);
    return Promise.resolve(aesKey(keyB64)).then(function (key) {
      return crypto.subtle.decrypt({ name: "AES-GCM", iv: iv, additionalData: head }, key, bytes.slice(head.length + 12));
    }).catch(function (e) {
      if (e instanceof TransferError) throw e;
      throw new TransferError("Файл не расшифровался: он для другого человека или другого телефона.");
    }).then(function (plain) {
      plain = new Uint8Array(plain);
      if (plain[0] === 0x1f && plain[1] === 0x8b) {
        if (!window.DecompressionStream) throw new TransferError("Браузер не умеет распаковывать файл — обновите его.");
        return piped(plain, new DecompressionStream("gzip"));
      }
      return plain;
    }).then(function (plain) { return JSON.parse(new TextDecoder().decode(plain)); });
  }

  function transferName(what, code) {
    var d = new Date(), pad = function (n) { return (n < 10 ? "0" : "") + n; };
    return (code ? code + "__" : "") + what + "-" + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) +
      "-" + pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds()) + ".coop";
  }

  function exportQueue() {
    return load().then(function (rec) {
      var user = rec && rec.data.user;
      if (!user || !user.transfer_key) {
        throw new TransferError("Нет ключа для обмена через MAX: откройте эту страницу один раз с интернетом.");
      }
      return queueList().then(function (list) {
        var local = list.filter(function (e) { return e.state === "local"; });
        if (!local.length) throw new TransferError("Неотправленных записей нет.");
        return Promise.all(local.map(function (e) {
          return (e.photo ? blobToDataUrl(e.photo) : Promise.resolve(null)).then(function (photo) {
            return { uuid: e.uuid, kind: e.kind, captured_at: e.captured_at, payload: e.payload, photo: photo };
          });
        })).then(function (entries) {
          var code = (rec.data.coop && rec.data.coop.code) || null;
          return seal({
            type: "coop-entries", version: TRANSFER_VERSION, coop: code, user_id: user.id,
            created_at: localIso(new Date()), entries: entries,
          }, user.transfer_key).then(function (bytes) {
            var name = transferName("zapisi", code);
            return { file: new File([bytes], name, { type: "application/octet-stream" }), count: local.length,
              uuids: local.map(function (e) { return e.uuid; }) };
          });
        });
      });
    });
  }

  function markExported(uuids) {
    return tx(QUEUE, "readwrite", function (s) {
      uuids.forEach(function (id) {
        var req = s.get(id);
        req.onsuccess = function () {
          var e = req.result;
          if (e && e.state === "local") { e.max_sent_at = Date.now(); s.put(e); }
        };
      });
    });
  }

  function importReply(file) {
    var rec;
    return load().then(function (r) {
      rec = r;
      var user = rec && rec.data.user;
      if (!user || !user.transfer_key) throw new TransferError("Нет ключа для обмена через MAX: откройте эту страницу один раз с интернетом.");
      return readBytes(file).then(function (bytes) { return unseal(bytes, user.transfer_key); });
    }).then(function (obj) {
      if (!obj || obj.type !== "coop-reply") throw new TransferError("Это не файл ответа бота.");
      if (obj.version !== TRANSFER_VERSION) throw new TransferError("Файл другой версии — обновите эту страницу с интернетом.");
      if (obj.user_id !== rec.data.user.id) throw new TransferError("Файл для другой учётной записи.");
      return queueList().then(function (list) {
        var pending = list.filter(function (e) { return e.state === "local"; });
        return markSent(pending, obj.results, obj.receipt_seq);
      }).then(function (n) {
        var snap = obj.snapshot;
        // Более старый ответ, чем уже загруженный, слепок не откатывает.
        var newer = !rec.replyAt || String(obj.created_at) >= rec.replyAt;
        if (!snap || snap.format !== SNAPSHOT_FORMAT || !newer) return { results: n, snapshot: false };
        // Картинки слепка через MAX не передаются — остаются прежние.
        return save({ etag: obj.etag, fetchedAt: Date.now(), replyAt: String(obj.created_at), data: snap })
          .then(function () { return { results: n, snapshot: true }; });
      });
    });
  }

  window.coopOffline = {
    load: load, refresh: refresh, sync: sync, wipe: wipe, isExpired: isExpired, mediaStatus: mediaStatus,
    queueAdd: queueAdd, queueList: queueList, queueRemove: queueRemove, sendQueue: sendQueue,
    nextReceipt: nextReceipt, MAX_AGE_DAYS: MAX_AGE_DAYS,
    exportQueue: exportQueue, markExported: markExported, importReply: importReply, TransferError: TransferError,
  };
})();
