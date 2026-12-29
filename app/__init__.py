import datetime as dt
import os
import logging

from flask import Flask, g, redirect, request, session, url_for
from flask_wtf import CSRFProtect

from config import Config
from .database import init_engine, run_migrations, init_app as init_db_lifecycle
from .rate_limit import limiter

csrf = CSRFProtect()

VENDOR_STATIC_MAX_AGE = 365 * 24 * 3600


class _App(Flask):
    def get_send_file_max_age(self, filename):
        """Сторонние библиотеки (static/vendor/<пакет>-<версия>/) — кэш на
        год: файл по такому пути никогда не меняется, новая версия кладётся
        по новому пути. Остальная статика — как по умолчанию у Flask
        (проверка свежести на каждом запросе), её меняем без смены имени."""
        if filename and filename.replace("\\", "/").startswith("vendor/"):
            return VENDOR_STATIC_MAX_AGE
        return super().get_send_file_max_age(filename)


def create_app(config_class=Config):
    app = _App(__name__)
    app.config.from_object(config_class)
    if app.config.get("BEHIND_PROXY"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    csrf.init_app(app)
    limiter.init_app(app)

    if not app.testing:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        from . import api_log
        api_log.install_app_log(app.config["LOG_FOLDER"], keep_days=app.config["API_LOG_KEEP_DAYS"])
        if app.config.get("API_LOG_ENABLED"):
            api_log.install(
                app.config["LOG_FOLDER"],
                keep_days=app.config["API_LOG_KEEP_DAYS"], max_body=app.config["API_LOG_MAX_BODY"],
            )

    # HTTP-запросы долгих операций — строками в окне прогресса (app/progress.py);
    # без открытого окна обёртка ничего не делает.
    from . import progress
    progress.install_http_hook()

    from .errors import register_error_handlers
    register_error_handlers(app)

    os.makedirs(os.path.dirname(app.config["SQLALCHEMY_DATABASE_URI"].replace("sqlite:///", "")), exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    os.makedirs(app.config["DVR_SNAPSHOT_FOLDER"], exist_ok=True)
    # 0o700: только сам процесс приложения может читать/писать сюда — здесь
    # лежат приватные ключи клиентских mTLS-сертификатов банка (см.
    # config.py: BANK_CERTS_FOLDER, app/bank_api/sberbank.py). В отличие от
    # UPLOAD_FOLDER, эта директория не имеет отдающего файлы HTTP-роута.
    os.makedirs(app.config["BANK_CERTS_FOLDER"], exist_ok=True, mode=0o700)
    os.chmod(app.config["BANK_CERTS_FOLDER"], 0o700)  # makedirs(mode=...) не применяет режим, если каталог уже существовал

    run_migrations(app.config["SQLALCHEMY_DATABASE_URI"])  # накатывает схему через Alembic, не трогая данные
    engine, _db_session = init_engine(app.config["SQLALCHEMY_DATABASE_URI"])
    from . import database as _database
    _database.STRICT_STRING_LENGTHS = bool(app.config.get("STRICT_STRING_LENGTHS"))
    init_db_lifecycle(app)

    from . import auth, i18n, theme, news_format, contact_format, comment_format, audit, mail_client, name_declension, accounting, vendor, chat_emoji, wiki_vars
    app.register_blueprint(auth.bp)
    i18n.init_app(app)
    vendor.init_app(app)
    chat_emoji.init_app(app)
    theme.init_app(app)
    app.jinja_env.globals["temp_password_locked"] = auth.temp_password_locked
    app.jinja_env.globals["audit_entity_url"] = audit.entity_url
    app.jinja_env.globals["audit_link_for"] = audit.link_for
    from . import coop_contacts
    app.jinja_env.globals["coop_contacts_line"] = coop_contacts.contacts_line
    app.jinja_env.globals["coop_primary_email"] = coop_contacts.primary_email
    app.jinja_env.globals["pd4_purpose"] = accounting.pd4_purpose
    from . import pay_to
    app.jinja_env.globals["pays_in_person"] = pay_to.is_personal
    app.jinja_env.globals["payment_methods"] = pay_to.PAYMENT_METHODS
    app.jinja_env.globals["coop_requisites_line"] = pay_to.requisites_line
    app.jinja_env.globals["render_news_html"] = news_format.render_html
    app.jinja_env.globals["news_excerpt"] = news_format.excerpt
    # Вики использует тот же markdown-рендер, что и новости (news_format.py
    # не завязан на модель News) — отдельное имя jinja-глобала для ясности
    # в шаблонах wiki/*.html. collapse_long_code=True — только у вики:
    # длинные страницы вики (например, конфиги устройств) чаще всего и есть
    # причина сворачивать листинги; новости короче, кнопка сворачивания там
    # не нужна (см. news_format.render_html docstring).
    # wiki_vars.substitute — живые данные ({{тариф_членам}} и т.п.) до
    # markdown-рендера, чтобы статьи не устаревали при смене тарифа.
    def render_wiki_html(text, page=None):
        # Пароли (||…|| на внутренних страницах) — только администратору, см. app/wiki_secrets.py.
        from . import wiki_secrets
        from .permissions import is_admin
        hide = page is not None and wiki_secrets.hidden_for(page.is_internal, is_admin())
        html = news_format.render_html(
            wiki_vars.substitute(wiki_secrets.mask_text(text) if hide else text), collapse_long_code=True)
        return wiki_secrets.unmask_html(html) if hide else html
    app.jinja_env.globals["render_wiki_html"] = render_wiki_html
    app.jinja_env.globals["wiki_variables"] = wiki_vars.variable_list
    app.jinja_env.globals["phone_link"] = contact_format.phone_link
    from .uploads import inline_viewable
    app.jinja_env.globals["file_viewable"] = inline_viewable
    from .phone_format import format_phone
    app.jinja_env.filters["phone"] = format_phone
    app.jinja_env.globals["phones_html"] = contact_format.phones_html
    app.jinja_env.globals["email_link"] = contact_format.email_link
    app.jinja_env.globals["telegram_link"] = contact_format.telegram_link
    app.jinja_env.globals["vk_link"] = contact_format.vk_link
    app.jinja_env.globals["max_link"] = contact_format.max_link
    app.jinja_env.globals["linkify_related_person"] = comment_format.linkify_related_person
    # Склонение ФИО для грамматически верных формулировок в исковых
    # документах («иск к Иванову Ивану Ивановичу», не «к Иванов Иван
    # Иванович») — см. app/name_declension.py.
    app.jinja_env.globals["fio_genitive"] = name_declension.genitive
    app.jinja_env.globals["fio_dative"] = name_declension.dative
    from . import postal_letters
    app.jinja_env.globals["status_label"] = postal_letters.status_label
    app.jinja_env.globals["status_badge"] = postal_letters.status_badge
    app.jinja_env.globals["api_status_label"] = postal_letters.api_status_label
    # Чек-бокс «Актуальные» у таблиц лицевых счетов (persons/detail.html,
    # garages/detail.html, finance/member_accounts.html) — см. models.py:
    # CORE_FEE_TYPE_CODES.
    from .models import CORE_FEE_TYPE_CODES
    app.jinja_env.globals["CORE_FEE_TYPE_CODES"] = CORE_FEE_TYPE_CODES
    # Р/сч на печатной квитанции ПД-4 — без пробелов-разрядов, даже если в
    # реквизитах кооператива номер внесён с ними для читаемости человеком
    # (см. accounting.account_digits).
    app.jinja_env.globals["account_digits"] = accounting.account_digits
    # Раскодированный (не-punycode) вид почтового адреса для показа — см.
    # mail_client.decode_idn_address. Фильтр (не global), чтобы работал и
    # через |map('decode_idn_address') для списка адресов (mailbox/message.html: to_addrs).
    app.jinja_env.filters["decode_idn_address"] = mail_client.decode_idn_address
    # Название установленного приложения без кавычек — см. main.app_display_name.
    from .main import app_display_name
    app.jinja_env.filters["app_display_name"] = app_display_name
    # Неразрывная типографика документов (шапки, тексты на бланке): «КоАП РФ»,
    # «№ 5», «серия 12 34», почта и сайт не рвутся по строкам — см. typography.
    # nobreak — для текста/Markup, nobreak_html — для сырого HTML из БД.
    from . import typography
    app.jinja_env.filters["nobreak"] = typography.nobreak
    app.jinja_env.filters["nobreak_html"] = typography.nobreak_html

    @app.before_request
    def _load_user():
        auth.load_logged_in_user()

    # Принудительная смена пароля (см. models.User.must_change_password,
    # setup_wizard.accounts_create — массово созданные учётные записи со
    # случайным паролем): пока флаг не снят, любая другая страница
    # редиректит сюда. static — иначе сломались бы CSS/JS/favicon даже на
    # самой странице смены пароля. Служебные адреса PWA (манифест, service
    # worker) и политика конфиденциальности — тоже: браузеру нужен сам файл,
    # а не редирект.
    _PASSWORD_CHANGE_ALLOWED_ENDPOINTS = {
        "auth.force_change_password", "auth.logout", "static",
        "main.web_manifest", "main.service_worker", "main.privacy", "main.pd_processing",
        "app_icon.icon", "favicon",
    }

    @app.before_request
    def _enforce_password_change():
        if g.user and g.user.must_change_password and request.endpoint not in _PASSWORD_CHANGE_ALLOWED_ENDPOINTS:
            return redirect(url_for("auth.force_change_password"))

    @app.context_processor
    def _inject_user():
        from sqlalchemy import or_
        from . import database
        from .models import (
            Cooperative, BoardChatMessage, RevisionChatMessage,
        )
        from . import attention
        from .accounting import balance as _balance
        from . import board_chat as _board_chat
        from . import chat_files as _chat_files
        from . import external_login as _external_login
        from . import features as _features
        from . import nav_sections as _nav_sections
        from .permissions import is_board, is_chairman, is_privileged, is_admin, can_manage_board_terms, can as _can, section_visible, shows, menu_sections
        coop = database.db_session.query(Cooperative).first()
        coop_name = (coop.short_name or coop.full_name) if coop and (coop.short_name or coop.full_name) else "ГСК"

        # «Требует внимания» — колокольчик в шапке, дашборд (см. app/attention.py)
        user = g.get("user")
        attention_counts = attention.counts(user)

        # непрочитанные сообщения чата правления (см. app/board_chat.py) —
        # свои сообщения не считаются непрочитанными; порог "прочитано по"
        # общий на все сообщения, не по каждому (User.board_chat_read_at)
        board_chat_unread = 0
        if user and is_board() and _features.enabled("board_chat"):
            since = user.board_chat_read_at or dt.datetime.min
            board_chat_unread = database.db_session.query(BoardChatMessage).filter(
                BoardChatMessage.created_at > since,
                BoardChatMessage.deleted_at.is_(None),
                # NULL — автор из мессенджера без привязки (мост, app/board_chat.py);
                # без is_(None) SQL-сравнение с NULL такие сообщения отбросило бы
                or_(BoardChatMessage.author_id.is_(None), BoardChatMessage.author_id != user.id),
            ).count()

        from . import member_chat as _member_chat
        member_chat_unread = _member_chat.unread_count(user) if user and _features.enabled("member_chat") else 0

        # то же самое для чата ревизионной комиссии (app/revision_chat.py)
        # — доступ не по User.role, а по членству в текущей комиссии
        is_revision_member = False
        revision_chat_unread = 0
        if user and user.person_id:
            from .governance import current_revision_commission_member_ids
            is_revision_member = user.person_id in current_revision_commission_member_ids()
            if is_revision_member:
                since = user.revision_chat_read_at or dt.datetime.min
                revision_chat_unread = database.db_session.query(RevisionChatMessage).filter(
                    RevisionChatMessage.created_at > since,
                    RevisionChatMessage.author_id != user.id,
                ).count()

        # Куда возвращать пользователя после входа, если он воспользуется
        # формой входа (дропдаун «Войти» в шапке, доступен на любой
        # странице — см. base.html, auth/_login_form.html), а не пришёл по
        # редиректу login_required с уже готовым ?next=: по умолчанию —
        # обратно на ТУ ЖЕ страницу, где стоял дропдаун, а не на дашборд.
        # На страницах самого auth (login/forgot-password/...) свой путь
        # для этого не годится — там либо уже есть явный next в query
        # (тогда он и используется), либо после входа нужно уйти на
        # главную (см. auth._complete_login: next_url пуст → main.index).
        explicit_next = request.args.get("next")
        if explicit_next:
            login_next_url = explicit_next
        elif request.blueprint == "auth":
            login_next_url = None
        else:
            login_next_url = request.path

        # Одноразовый флаг из auth.force_change_password (галочка «получать
        # push-уведомления» на форме принудительной смены пароля при первом
        # входе, см. её докстринг) — просим разрешение на push прямо на
        # первой странице ПОСЛЕ входа (см. base.html), а не только глубоко в
        # настройках профиля (cabinet/profile.html, тот же поток, но по
        # кнопке). session.pop — сработает ровно один раз, на следующем же
        # рендере уйдёт. webpush_public_key достаём только тут же, не на
        # каждой странице — он нужен исключительно для этого одноразового
        # запроса.
        webpush_prompt = False
        webpush_public_key = None
        if user and session.pop("webpush_prompt", False):
            from . import webpush as _webpush
            webpush_public_key = _webpush.get_or_create_settings().public_key
            webpush_prompt = True

        # Вышли из учётной записи — стереть оффлайн-слепок на устройстве
        # (флаг ставит auth.logout, база стирается скриптом в base.html).
        offline_wipe = session.pop("offline_wipe", False) if user is None else False

        return {
            "current_user": user, "coop_name": coop_name, "balance": _balance,
            "offline_wipe": offline_wipe,
            "is_board": is_board, "is_chairman": is_chairman, "is_privileged": is_privileged, "is_admin": is_admin, "can_manage_board_terms": can_manage_board_terms, "can": _can,
            "section_visible": section_visible, "shows": shows,
            "menu_sections": menu_sections, "feature_on": _features.enabled,
            "nav_sections": _nav_sections.visible_sections, "current_nav_section_code": _nav_sections.current_section_code,
            "pending_pd_count": attention_counts["pd"],
            "pending_votes_count": attention_counts["votes"],
            "board_chat_unread_count": board_chat_unread,
            "member_chat_unread_count": member_chat_unread,
            "chat_pdf_max_bytes": _chat_files.PDF_MAX_BYTES,
            "board_chat_reactions": _board_chat.REACTIONS,
            "is_revision_commission_member": is_revision_member,
            "revision_chat_unread_count": revision_chat_unread,
            "pending_proposals_count": attention_counts["proposals"],
            "pending_applications_count": attention_counts["applications"],
            "mailbox_unread_count": attention_counts["mail"],
            "attention_items": attention.items(user, attention_counts),
            "attention_total": attention.total(attention_counts),
            "login_next_url": login_next_url,
            # Кнопки «Яндекс ID»/«VK ID» на форме входа — только для
            # анонимного посетителя (см. auth/_login_form.html).
            "external_login_providers": _external_login.enabled_providers() if user is None else [],
            "webpush_prompt": webpush_prompt,
            "webpush_public_key": webpush_public_key,
        }

    from .main import bp as main_bp
    from .garages import bp as garages_bp
    from .persons import bp as persons_bp
    from .finance import bp as finance_bp

    from .meetings import bp as meetings_bp
    from .cooperative import bp as cooperative_bp
    from .bank_sync import bp as bank_sync_bp
    from .bank_webhooks import bp as bank_webhooks_bp
    from .cabinet import bp as cabinet_bp
    from .power import bp as power_bp
    from .electricity_monitor import bp as electricity_monitor_bp
    from .control_meters import bp as control_meters_bp
    from .mailbox import bp as mailbox_bp
    from .counterparties import bp as counterparties_bp
    from .counterparty_sync import bp as counterparty_sync_bp
    from .pd4 import bp as pd4_bp
    from .governance import bp as governance_bp
    from .penalty import bp as penalty_bp
    from .voting import bp as voting_bp
    from .proposals import bp as proposals_bp
    from .applications import bp as applications_bp
    from .certificates import bp as certificates_bp
    from .documents import bp as documents_bp
    from .facsimile import bp as facsimile_bp
    from .app_icon import bp as app_icon_bp
    from .news import bp as news_bp
    from .news_gallery import bp as news_gallery_bp
    from .bulletin import bp as bulletin_bp
    from .forum import bp as forum_bp
    from .wiki import bp as wiki_bp
    from .setup_wizard import bp as setup_wizard_bp
    from .surveillance import bp as surveillance_bp
    from .sms_settings import bp as sms_settings_bp
    from .notification_groups import bp as notification_groups_bp
    from .telegram_settings import bp as telegram_settings_bp
    from .max_settings import bp as max_settings_bp
    from .external_login import bp as external_login_bp
    from .board_chat import bp as board_chat_bp
    from .member_chat import bp as member_chat_bp
    from .revision_chat import bp as revision_chat_bp
    from .legal_docs import bp as legal_docs_bp
    from .postal_letters import bp as postal_letters_bp, agent_bp as postal_agent_bp
    from .annual_reports import bp as annual_reports_bp
    from .year_report import bp as year_report_bp
    from . import budget_plan  # noqa: F401 — маршруты планирования сметы на том же blueprint
    from .system_logs import bp as system_logs_bp
    from .meter_photos import bp as meter_photos_bp
    from .offline import bp as offline_bp
    from .offline_sync import bp as offline_sync_bp
    from .yadisk_probe import bp as yadisk_probe_bp, legacy_bp as yadisk_probe_legacy_bp
    from .disk_exchange import bp as disk_exchange_bp
    from .max_router import bp as max_route_bp
    from .garage_map import bp as garage_map_bp
    from . import garage_map_devices  # noqa: F401 — связь с устройствами сети на том же blueprint
    from . import net_backup  # noqa: F401 — копии настроек OpenWrt, тот же blueprint
    from . import net_monitor  # noqa: F401 — состояние сети, тот же blueprint

    # Разделы, отключённые администратором (app/features.py), — 404.
    from . import features, nav_sections
    app.before_request(features.guard)
    app.register_blueprint(features.bp)
    app.register_blueprint(nav_sections.bp)
    from .supervisors import bp as supervisors_bp
    app.register_blueprint(supervisors_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(garages_bp)
    app.register_blueprint(garage_map_bp)
    app.register_blueprint(persons_bp)
    app.register_blueprint(finance_bp)
    from .collection_sheets import bp as collection_sheets_bp
    app.register_blueprint(collection_sheets_bp)

    app.register_blueprint(meetings_bp)
    app.register_blueprint(cooperative_bp)
    app.register_blueprint(bank_sync_bp)
    # Уведомления банка о новых операциях: без сессии и CSRF-токена, подлинность — по подписи.
    csrf.exempt(bank_webhooks_bp)
    app.register_blueprint(bank_webhooks_bp)
    app.register_blueprint(cabinet_bp)
    app.register_blueprint(power_bp)
    app.register_blueprint(electricity_monitor_bp)
    app.register_blueprint(control_meters_bp)
    app.register_blueprint(mailbox_bp)
    app.register_blueprint(counterparties_bp)
    app.register_blueprint(counterparty_sync_bp)
    app.register_blueprint(pd4_bp)
    app.register_blueprint(governance_bp)
    app.register_blueprint(penalty_bp)
    app.register_blueprint(voting_bp)
    app.register_blueprint(proposals_bp)
    app.register_blueprint(applications_bp)
    app.register_blueprint(certificates_bp)
    app.register_blueprint(documents_bp)
    app.register_blueprint(facsimile_bp)
    app.register_blueprint(app_icon_bp)
    app.register_blueprint(news_bp)
    app.register_blueprint(news_gallery_bp)
    app.register_blueprint(bulletin_bp)
    app.register_blueprint(forum_bp)
    app.register_blueprint(wiki_bp)
    app.register_blueprint(setup_wizard_bp)
    app.register_blueprint(surveillance_bp)
    app.register_blueprint(sms_settings_bp)
    app.register_blueprint(notification_groups_bp)
    app.register_blueprint(telegram_settings_bp)
    app.register_blueprint(max_settings_bp)
    app.register_blueprint(external_login_bp)
    app.register_blueprint(board_chat_bp)
    app.register_blueprint(member_chat_bp)
    app.register_blueprint(revision_chat_bp)
    app.register_blueprint(legal_docs_bp)
    app.register_blueprint(postal_letters_bp)
    # Агент ЭЗП ходит со своим Bearer-токеном, без сессии и CSRF-токена формы.
    csrf.exempt(postal_agent_bp)
    app.register_blueprint(postal_agent_bp)
    from .garage_modules import bp as garage_modules_bp
    from .device_api import bp as device_api_bp
    app.register_blueprint(garage_modules_bp)
    # Модули автоматики ходят со своим Bearer-токеном, без сессии и CSRF.
    csrf.exempt(device_api_bp)
    app.register_blueprint(device_api_bp)
    app.register_blueprint(annual_reports_bp)
    app.register_blueprint(year_report_bp)
    app.register_blueprint(system_logs_bp)
    from .charge_rules import bp as charge_rules_bp
    app.register_blueprint(charge_rules_bp)
    app.register_blueprint(meter_photos_bp)
    app.register_blueprint(offline_bp)
    app.register_blueprint(offline_sync_bp)
    app.register_blueprint(yadisk_probe_bp)
    app.register_blueprint(yadisk_probe_legacy_bp)
    app.register_blueprint(disk_exchange_bp)
    app.register_blueprint(max_route_bp)
    csrf.exempt(max_route_bp)  # вызывает основной кооператив, защита — общий секрет

    return app
