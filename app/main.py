import datetime as dt
import json
import os
from decimal import Decimal

from flask import Blueprint, render_template, redirect, url_for, Response, request, g, jsonify, current_app
from sqlalchemy import func

from . import attention as attention_counts
from . import database
from .auth import login_required
from .permissions import is_board
from .models import (
    Garage, Person, GeneralMeeting, AnnualReport, MemberAccount, Charge, Payment, AuditLog, ChargeAllocation,
    PowerPhaseDevice, MailboxSettings, BankAccount, ChargeRegistryFile,
)
from .accounting import cooperative_balance
from .permissions import is_admin, is_chairman
from .i18n import translate as _
from .setup_wizard import wizard_status
from . import mail_client
from . import bank_sync
from . import backup_status
from .mail_client import MailError, DEFAULT_FOLDER

bp = Blueprint("main", __name__)

_APP_NAME_QUOTES = str.maketrans("", "", "\"'«»„“”‘’")


def app_display_name(name: str | None) -> str:
    """Название установленного приложения (PWA) — без кавычек: часть
    Android-лаунчеров обрезает их у ярлыка, а Chrome, сверяя ярлык с
    манифестом, снова и снова предлагал «переименовать» ГМ Восход в
    ГМ "Восход". Тот же текст — в apple-mobile-web-app-title (base.html),
    иначе на iPhone ярлык называется заголовком открытой страницы."""
    return " ".join((name or "ГСК").translate(_APP_NAME_QUOTES).split()) or "ГСК"

RECENT_ACTIVITY_LIMIT = 8  # последних записей журнала аудита на панели — сама панель, не замена /governance/audit-log
MAIL_PREVIEW_LIMIT = 5  # последних писем во входящих для виджета на панели — сама панель, не замена /mailbox/

# Service worker для push-уведомлений браузера (app/webpush.py) — отдаётся
# с корня сайта (не из /static/), чтобы область действия по умолчанию
# была "/", а не "/static/" (scope службы-worker'а — путь, из которого он
# отдан, если не указано иначе). Сам он ничего не показывает, кроме
# push-события — вся логика (что показывать) приходит в теле пуша,
# см. webpush.send: data={"title":..., "body":..., "url":...}.
_SERVICE_WORKER_JS = """
self.addEventListener('push', function (event) {
  var data = {};
  try { data = event.data.json(); } catch (e) {}
  var title = data.title || 'Уведомление';
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || '',
    icon: '/app-icon/icon-192.png',
    data: { url: data.url || '/', back: data.back || null }
  }));
});
// Клик — переходим туда, откуда пришло уведомление (data.url — путь на
// сайте, см. webpush.send). Если окно сайта/приложения уже открыто —
// переводим его на этот адрес и выводим на передний план (иначе в PWA
// плодились бы окна), если нет или navigate() недоступен (окно ещё не под
// контролем этого worker'а) — открываем новое: в установленном PWA адрес
// внутри scope открывается в окне приложения.
self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var data = event.notification.data || {};
  var target = new URL(data.url || '/', self.location.origin);
  // «Назад» с открытой страницы — в раздел, к которому она относится
  // (notifications.back_path), а не на то, что было в окне до уведомления:
  // страница сама подставит его в историю (pushBack в base.html).
  if (data.back) target.searchParams.set('push_back', data.back);
  var url = target.href;
  event.waitUntil(clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function (list) {
    // Только окна с обычными страницами сайта: вкладка, где когда-то открыли
    // сам этот скрипт (/service-worker.js — тоже в scope «/»), манифест или
    // файл из /static/, не годится — иначе письмо открывалось в ней и «Назад»
    // возвращал на исходник JS. Видимое окно — в приоритете.
    var client = null;
    for (var i = 0; i < list.length; i++) {
      var u = new URL(list[i].url);
      if (u.origin !== self.location.origin) continue;
      if (u.pathname === '/service-worker.js' || u.pathname === '/manifest.webmanifest'
          || u.pathname.indexOf('/static/') === 0 || u.pathname.indexOf('/app-icon/') === 0) continue;
      if (!client || (list[i].visibilityState === 'visible' && client.visibilityState !== 'visible')) client = list[i];
    }
    if (!client) return clients.openWindow(url);
    var focused = client.focus ? client.focus() : Promise.resolve(client);
    return Promise.resolve(focused).then(function (c) {
      c = c || client;
      if (c.url === url) return c;
      if (!('navigate' in c)) return clients.openWindow(url);
      return c.navigate(url).then(function (navigated) {
        return navigated || clients.openWindow(url);
      });
    }).catch(function () { return clients.openWindow(url); });
  }));
});
"""


# Оффлайн-режим правления (app/offline.py): при установке worker кеширует
# оффлайн-страницу и её статику; когда сайт недоступен (на территории ГСК —
# только белые списки), переход на страницу сайта показывает её вместо
# ошибки браузера. При белых списках запрос часто не падает, а просто
# висит: страница не ответила за SLOW_MS — worker коротко проверяет, жив ли
# сервер (/offline/ping, PING_TIMEOUT_MS): не отвечает — оффлайн-страница,
# отвечает — ждём саму страницу дальше (долгий отчёт или PDF не должен
# подменяться оффлайн-страницей).
# Версия кеша — хеш содержимого: поменялась страница или скрипт — меняется
# и текст worker'а, браузер ставит его заново и перекачивает кеш.
# Режим белых списков отключён («Разделы сайта»): worker остаётся только
# ради push-уведомлений, а кеши режима с телефонов убирает.
_OFFLINE_OFF_SERVICE_WORKER_JS = """
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) {
      return k.indexOf('coop-offline-') === 0 || k === 'coop-media';
    }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
"""

_OFFLINE_SERVICE_WORKER_JS = """
var OFFLINE_CACHE = 'coop-offline-%(version)s';
var OFFLINE_URL = %(offline_url)s;
// Страницы, которые открываются из кеша и без сайта (оффлайн-страница и
// проверка канала Яндекс Диска, app/yadisk_probe.py).
var CACHED_PAGES = %(cached_pages)s;
var PRECACHE = %(precache)s;
var SLOW_MS = 8000;
var PING_TIMEOUT_MS = 4000;
var PING_URL = %(ping_url)s;
// Картинки оффлайн-слепка (static/offline/store.js: MEDIA_CACHE) — у каждой
// неизменный адрес, поэтому из кеша, если есть, и на страницах сайта тоже.
var MEDIA_CACHE = 'coop-media';
var MEDIA_PREFIXES = %(media_prefixes)s;

self.addEventListener('install', function (event) {
  // cache: 'reload' — мимо HTTP-кеша браузера: у /static/ нет
  // Cache-Control, и браузер часами считает старую копию свежей — новая
  // версия worker'а положила бы в свой кеш старый скрипт.
  event.waitUntil(caches.open(OFFLINE_CACHE).then(function (cache) {
    return cache.addAll(PRECACHE.map(function (url) { return new Request(url, { cache: 'reload' }); }));
  }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener('activate', function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) {
      return k.indexOf('coop-offline-') === 0 && k !== OFFLINE_CACHE;
    }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

function offlinePage() {
  return caches.open(OFFLINE_CACHE).then(function (cache) { return cache.match(OFFLINE_URL); });
}

// На мобильном интернете отдельные запросы часто обрываются сразу
// («Failed to fetch» за 0,4 с) к любым адресам, следующий проходит:
// прежде чем решить, что сайта нет, — повторы с паузой.
var RETRY_DELAYS_MS = [700, 1500];
function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function fetchRetry(request, attempt) {
  attempt = attempt || 0;
  return fetch(request).catch(function (err) {
    if (attempt >= RETRY_DELAYS_MS.length || self.navigator.onLine === false) throw err;
    return wait(RETRY_DELAYS_MS[attempt]).then(function () { return fetchRetry(request, attempt + 1); });
  });
}

// Жив ли сервер: маленький запрос с коротким тайм-аутом (обрыв — ещё раз).
function pingOnce() {
  var ctrl = new AbortController();
  var timer = setTimeout(function () { ctrl.abort(); }, PING_TIMEOUT_MS);
  return fetch(PING_URL, { cache: 'no-store', signal: ctrl.signal })
    .then(function (r) { return r.ok; }, function () { return null; })
    .finally(function () { clearTimeout(timer); });
}
function serverAlive() {
  return pingOnce().then(function (ok) {
    return ok === null ? wait(RETRY_DELAYS_MS[0]).then(pingOnce).then(function (again) { return !!again; }) : ok;
  });
}

function networkOrOffline(request) {
  return new Promise(function (resolve, reject) {
    var settled = false;
    function finish(response) { if (!settled) { settled = true; resolve(response); } }
    fetchRetry(request).then(finish, function (err) {
      offlinePage().then(function (page) {
        if (page) finish(page);
        else if (!settled) { settled = true; reject(err); }
      });
    });
    setTimeout(function () {
      if (settled) return;
      serverAlive().then(function (alive) {
        if (alive || settled) return;  // сервер есть — страница просто долгая, ждём
        offlinePage().then(function (page) { if (page) finish(page); });
      });
    }, SLOW_MS);
  });
}

self.addEventListener('fetch', function (event) {
  var request = event.request;
  if (request.method !== 'GET') return;
  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (MEDIA_PREFIXES.some(function (p) { return url.pathname.indexOf(p) === 0; })) {
    // Картинка или вложение вики (в том числе открытое как страница) — из кеша.
    event.respondWith(caches.open(MEDIA_CACHE).then(function (cache) {
      return cache.match(request);
    }).then(function (cached) { return cached || fetch(request); }));
    return;
  }
  if (request.mode === 'navigate') {
    if (CACHED_PAGES.indexOf(url.pathname) !== -1) {
      event.respondWith(caches.open(OFFLINE_CACHE).then(function (cache) {
        return cache.match(url.pathname);
      }).then(function (page) { return page || fetch(request); }));
    } else {
      event.respondWith(networkOrOffline(request));
    }
    return;
  }
  if (PRECACHE.indexOf(url.pathname) !== -1) {
    // Статика с версией в пути (vendor) и скрипты оффлайн-страницы — из кеша
    // (?хеш у шрифтов иконок в CSS не учитываем).
    event.respondWith(caches.open(OFFLINE_CACHE).then(function (cache) {
      return cache.match(request, { ignoreSearch: true });
    }).then(function (cached) { return cached || fetch(request); }));
  }
});
"""


def _offline_precache() -> list[str]:
    vendor_url = current_app.jinja_env.globals["vendor_url"]
    return [
        url_for("offline.app_shell"),
        url_for("static", filename="offline/store.js"),
        url_for("static", filename="offline/map_pan.js"),
        url_for("static", filename="offline/map.js"),
        url_for("static", filename="offline/app.js"),
        url_for("yadisk_probe.page"),
        url_for("static", filename="offline/yadisk_test.js"),
        url_for("static", filename="favicon-32x32.png"),
        vendor_url("bootstrap", "bootstrap.min.css"),
        vendor_url("bootstrap-icons", "bootstrap-icons.min.css"),
        vendor_url("bootstrap-icons", "fonts/bootstrap-icons.woff2"),
        vendor_url("bootstrap-icons", "fonts/bootstrap-icons.woff"),
    ]


def _offline_service_worker_js() -> str:
    import hashlib

    precache = _offline_precache()
    digest = hashlib.sha256(json.dumps(precache).encode())
    digest.update(render_template("offline/app.html").encode())
    from .yadisk_probe import page_html as probe_page_html
    digest.update(probe_page_html().encode())
    for name in ("store.js", "map_pan.js", "map.js", "app.js", "yadisk_test.js"):
        with open(os.path.join(current_app.static_folder, "offline", name), "rb") as f:
            digest.update(f.read())
    return _OFFLINE_SERVICE_WORKER_JS % {
        "version": digest.hexdigest()[:16],
        "offline_url": json.dumps(url_for("offline.app_shell")),
        "cached_pages": json.dumps([url_for("offline.app_shell"), url_for("yadisk_probe.page")]),
        "ping_url": json.dumps(url_for("offline.ping")),
        "precache": json.dumps(precache),
        "media_prefixes": json.dumps([
            "/garages/map/object/photos/", url_for("garage_map.background_file"), "/wiki/attachments/",
            "/garages/photos/",
        ]),
    }


@bp.route("/service-worker.js")
def service_worker():
    # Открыли адрес скрипта как страницу (вручную, из истории вкладки) —
    # на главную: показывать исходник незачем. Браузер, регистрируя
    # worker, шлёт Sec-Fetch-Dest: serviceworker, его это не касается.
    if request.headers.get("Sec-Fetch-Dest") == "document":
        return redirect(url_for("main.index"))
    from .features import enabled as feature_on
    offline_js = _offline_service_worker_js() if feature_on("offline") else _OFFLINE_OFF_SERVICE_WORKER_JS
    resp = Response(_SERVICE_WORKER_JS + offline_js, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.route("/manifest.webmanifest")
def web_manifest():
    """Манифест PWA: с ним Chrome на Android предлагает «Установить
    приложение» (иконка на рабочем столе, без адресной строки), см. также
    кнопку установки (_install_app.html). Маршрут, а не файл в
    static: название — из карточки кооператива, у каждого кооператива с
    одного кода своё. Иконки — загруженная председателем (app/app_icon.py),
    пока её нет — стандартные из static/."""
    from .models import Cooperative

    coop = database.db_session.query(Cooperative).first()
    name = app_display_name(coop and (coop.short_name or coop.full_name))
    from .app_icon import app_icon_url
    icon = lambda filename, size, purpose: {  # noqa: E731
        "src": app_icon_url(filename), "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose,
    }
    manifest = {
        "name": name,
        "short_name": name,
        "lang": "ru",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#0d6efd",  # как <meta name="theme-color"> в base.html
        "icons": [
            icon("icon-192.png", 192, "any"),
            icon("icon-512.png", 512, "any"),
            icon("icon-maskable-512.png", 512, "maskable"),
        ],
        # Ссылка на само это PWA — по ней Chrome на Android отвечает через
        # navigator.getInstalledRelatedApps(), установлено ли приложение (см.
        # _install_app.html). Адрес должен в точности совпадать с адресом
        # манифеста; https явно — PWA ставится только по HTTPS, а за прокси
        # без BEHIND_PROXY=1 (ProxyFix) url_for(_external=True) дал бы http://.
        "related_applications": [
            {"platform": "webapp", "url": f"https://{request.host}{url_for('main.web_manifest')}"},
        ],
    }
    return Response(json.dumps(manifest, ensure_ascii=False), mimetype="application/manifest+json")


@bp.route("/privacy")
def privacy():
    """Политика конфиденциальности — общедоступна (ссылка со страницы входа):
    сайт обрабатывает персональные данные членов кооператива (152-ФЗ)."""
    from .models import Cooperative

    coop = database.db_session.query(Cooperative).first()
    return render_template("privacy.html", coop=coop)


@bp.route("/personal-data")
def pd_processing():
    """Условия обработки персональных данных — общедоступны, на них ведёт
    неактивная галочка формы входа (auth/_login_form.html)."""
    from .models import Cooperative

    coop = database.db_session.query(Cooperative).first()
    return render_template("pd_processing.html", coop=coop)


@bp.route("/")
def index():
    """Главная страница сайта — общедоступна: новости кооператива, превью
    видеонаблюдения и (только вошедшим) последние объявления с доски.
    Гостю объявления на главной не показываются — посторонние
    регистрировались, чтобы подать объявление о покупке гаража. Раньше на этом месте был
    голый редирект — анонимного на auth.login, вошедшего на dashboard();
    теперь и то, и другое просто пункты меню (шапка видна всегда, см.
    base.html), а не обязательные точки входа — по прямой просьбе не
    уводить человека принудительно на дашборд/«мои гаражи» сразу после
    входа (см. auth._complete_login)."""
    from .news import latest_news
    from .surveillance import recorders_with_combined_snapshots
    from .bulletin import latest_posts, CATEGORY_LABELS

    recorders, combined_updated_at = recorders_with_combined_snapshots()
    from .news import news_channels

    return render_template(
        "home.html", news_items=latest_news(),
        news_channels=news_channels() if g.get("user") else [],
        recorders=recorders, combined_updated_at=combined_updated_at,
        bulletin_posts=latest_posts() if g.get("user") else [], bulletin_category_labels=CATEGORY_LABELS,
    )


def _mail_preview() -> dict:
    """Последние письма входящих для виджета на панели — живое IMAP/POP3-
    подключение, как и у самой /mailbox/ (см. mailbox.py), без кэширования
    в БД. При недоступности почты или отсутствии настройки виджет просто
    показывает соответствующее сообщение, не ломая дашборд целиком (панель
    открывают часто, отдельная письмовая подсистема не должна валить её при
    временной недоступности почтового сервера)."""
    settings = database.db_session.query(MailboxSettings).first()
    is_configured = bool(settings and settings.incoming_host and settings.username and settings.password_encrypted)
    if not is_configured:
        return {"is_configured": False, "messages": None, "error": None}

    try:
        with mail_client.get_incoming_client(settings) as client:
            page = client.list_messages(page=1, page_size=MAIL_PREVIEW_LIMIT, folder=DEFAULT_FOLDER)
    except MailError as exc:
        return {"is_configured": True, "messages": None, "error": str(exc)}

    return {"is_configured": True, "messages": page.messages, "error": None}


def _debt_summary(garage_ids: set[int] | None = None) -> dict:
    """
    garage_ids — только счета этих гаражей (supervisors.data_scope), None — все.

    Сумма долга и число счетов с отрицательным балансом — по ВСЕМ активным
    лицевым счетам членов (взносы/налог/пеня вместе, тот же знак, что и
    accounting.balance: отрицательное = долг). Разом, двумя агрегатными
    запросами (GROUP BY account_id), а не циклом с balance() по каждому
    счёту — на дашборде, который открывают часто, это не должно стоить
    отдельного запроса на каждый лицевой счёт кооператива.
    """
    own = [] if garage_ids is None else [MemberAccount.garage_id.in_(garage_ids)]
    charged_by_account = dict(
        database.db_session.query(Charge.account_id, func.sum(Charge.amount))
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .filter(MemberAccount.is_archived.is_(False), *own)
        .group_by(Charge.account_id)
        .all()
    )
    paid_by_account = dict(
        database.db_session.query(Payment.account_id, func.sum(Payment.amount))
        .join(MemberAccount, Payment.account_id == MemberAccount.id)
        .filter(MemberAccount.is_archived.is_(False), *own)
        .group_by(Payment.account_id)
        .all()
    )
    total_debt = Decimal("0")
    accounts_in_debt = 0
    for account_id, charged in charged_by_account.items():
        paid = paid_by_account.get(account_id, Decimal("0"))
        account_balance = paid - charged
        if account_balance < 0:
            total_debt += account_balance
            accounts_in_debt += 1
    return {"total_debt": total_debt, "accounts_in_debt": accounts_in_debt}


def _collection_rate(year: int, garage_ids: set[int] | None = None) -> Decimal | None:
    """
    garage_ids — только счета этих гаражей, None — все.

    % собираемости за год — какая доля начисленного за год (по активным
    счетам членов) уже реально оплачена. Считается точно через
    ChargeAllocation (разнесение платежей по начислениям FIFO, см.
    accounting.reallocate_member_charges), а не через общий баланс счёта,
    который мог получить оплату вперемешку за разные годы. None, если за
    этот год ничего не начислялось — делить не на что.
    """
    own = [] if garage_ids is None else [MemberAccount.garage_id.in_(garage_ids)]
    total_charged = (
        database.db_session.query(func.sum(Charge.amount))
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .filter(MemberAccount.is_archived.is_(False), Charge.year == year, *own)
        .scalar()
    ) or Decimal("0")
    if total_charged == 0:
        return None
    total_paid = (
        database.db_session.query(func.sum(ChargeAllocation.amount))
        .join(Charge, ChargeAllocation.charge_id == Charge.id)
        .join(MemberAccount, Charge.account_id == MemberAccount.id)
        .filter(MemberAccount.is_archived.is_(False), Charge.year == year, *own)
        .scalar()
    ) or Decimal("0")
    return (total_paid / total_charged * 100).quantize(Decimal("0.1"))


@bp.route("/attention")
def attention():
    """Опрос колокольчика «Требует внимания» (base.html, раз в минуту с
    видимой вкладки): сумма для бейджа/заголовка вкладки/иконки приложения,
    готовый HTML списка и счётчик почты для остальных её бейджей. Без
    login_required: тот при истёкшей сессии редиректит с flash «войдите»,
    и фоновый опрос оставил бы это сообщение на следующей странице."""
    if g.user is None:
        return jsonify(error="unauthorized"), 401
    by_key = attention_counts.counts(g.user)
    total = attention_counts.total(by_key)
    html = render_template(
        "_attention_menu.html",
        attention_items=attention_counts.items(g.user, by_key), attention_total=total,
    )
    return jsonify(total=total, html=html, mailbox_unread=by_key["mail"])


@bp.route("/dashboard")
@login_required
def dashboard():
    # рядовой член кооператива не видит общую сводку по кооперативу —
    # для него "панель" это сразу список его гаражей (личный кабинет)
    if not is_board():
        return redirect(url_for("cabinet.garages"))

    # Старшему — долги, собираемость, гаражи и люди по его гаражам; баланс
    # кооператива, активность и «Требует внимания» — общие.
    from .supervisors import data_scope, persons_of_garages
    own = data_scope()
    own_ids = own["garage_ids"]
    current_year = dt.date.today().year
    # Собираемость — за текущий год и 2 предыдущих (3 года), только те, где
    # вообще были начисления (_collection_rate возвращает None, если начислять
    # было нечего, — год просто пропускается, а не показывается нулём).
    collection_rates = [
        (year, rate)
        for year in (current_year, current_year - 1, current_year - 2)
        for rate in [_collection_rate(year, own_ids)]
        if rate is not None
    ]
    stats = {
        "garages_count": database.db_session.query(Garage).filter(
            Garage.abandoned.is_(False), *([] if own_ids is None else [Garage.id.in_(own_ids)])).count(),
        "persons_count": database.db_session.query(Person).count() if own_ids is None else len(persons_of_garages(own_ids)),
        "last_meeting": database.db_session.query(GeneralMeeting).order_by(GeneralMeeting.date.desc()).first(),
        # Черновик отчёта видит только правление (annual_reports._visible).
        "last_report": database.db_session.query(AnnualReport).filter(
            AnnualReport.status != AnnualReport.STATUS_DRAFT if not is_board() else True
        ).order_by(AnnualReport.year.desc()).first(),
        "coop_balance": cooperative_balance(),
        "collection_rates": collection_rates,
        **_debt_summary(own_ids),
    }

    recent_activity = (
        database.db_session.query(AuditLog)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(RECENT_ACTIVITY_LIMIT)
        .all()
    )

    setup_status = wizard_status() if is_admin() else None

    # Напоминание председателю перезалить реестр начислений в СберБизнес
    # Онлайн — по счетам, где реестр уже формировали и он устарел (см.
    # bank_sync.charge_registry_staleness). Строки реестра собираем только
    # если есть что сравнивать.
    stale_registries = []
    if is_chairman():
        # Только действующие счета в Сбере: у архивного счёта (переехали в
        # другой банк) устаревший реестр — не повод для напоминания.
        accounts_with_registry = [
            account for account in (
                database.db_session.query(BankAccount)
                .filter(BankAccount.id.in_(database.db_session.query(ChargeRegistryFile.bank_account_id)))
                .all()
            )
            if account.registries_available
        ]
        if accounts_with_registry:
            # Строки реестра зависят от счёта только через % комиссии банка
            # (сумма к оплате за электричество) — собираем один раз на
            # каждый различный процент, а не на каждый счёт.
            items_by_fee = {}
            for bank_account in accounts_with_registry:
                if bank_account.bank_fee_percent not in items_by_fee:
                    items_by_fee[bank_account.bank_fee_percent] = bank_sync._charge_registry_items(bank_account)
                registry_items = items_by_fee[bank_account.bank_fee_percent]
                staleness = bank_sync.charge_registry_staleness(bank_account, registry_items)
                if staleness and staleness["changed"]:
                    stale_registries.append((bank_account, staleness))

    # Для виджета мониторинга электроэнергии на панели — только список
    # устройств (id/label), сами данные графика подтягивает JS с
    # electricity_monitor.history_data (см. dashboard.html), чтобы не
    # дублировать здесь его логику формирования точек.
    from .features import enabled as feature_on
    electricity_devices = (
        database.db_session.query(PowerPhaseDevice)
        .order_by(PowerPhaseDevice.sort_order, PowerPhaseDevice.id)
        .all()
    ) if feature_on("electricity_monitor") else []

    # Свежесть внешних копий (app/backup_status.py) — только председателю.
    backup_warnings = []
    if is_chairman():
        log_dir = current_app.config["LOG_FOLDER"]
        backup_dir = os.environ.get("BACKUP_DIR") or os.path.join(os.path.dirname(log_dir), "backups")
        backup_warnings = backup_status.backup_warnings(log_dir, backup_dir)
    # Копии настроек сетевого оборудования (app/net_backup.py) — администратору.
    if is_admin():
        from .net_backup import stale_devices
        for obj in stale_devices():
            name = obj.title or obj.hostname or obj.ip_address or str(obj.id)
            backup_warnings.append(
                _("Копия настроек «{name}» не снималась с {date}: {error}", name=name,
                  date=obj.backup_ok_at.strftime("%d.%m.%Y") if obj.backup_ok_at else "—",
                  error=obj.backup_error or _("проверьте cron backup_network"))
                if obj.backup_ok_at else
                _("Копия настроек «{name}» ни разу не снялась: {error}", name=name,
                  error=obj.backup_error or _("проверьте cron backup_network")))

    return render_template(
        "dashboard.html", scopes=own["scopes"], scope=own["scope"], stats=stats, recent_activity=recent_activity, setup_status=setup_status,
        electricity_devices=electricity_devices, mail_preview=_mail_preview(),
        stale_registries=stale_registries, backup_warnings=backup_warnings,
    )
