"""
Пароли в вики. На внутренних страницах (is_internal, только правлению)
скрытый текст ||…|| — секрет: его видит только администратор сайта
(User.is_admin). Остальное правление видит страницу целиком, а вместо
секрета — «🔒 скрыто»: как что устроено в кооперативе, знают все, пароли —
только администраторы.

На открытых страницах ||…|| остаётся просто скрытым текстом (пароль Wi-Fi
для членов кооператива и т.п.): его видят все, кто видит страницу.

Секрет не попадает в HTML ни на странице, ни в оффлайн-слепке, ни в форме
правки: там вместо него метка ||🔒 скрыто N||, а при сохранении метки
возвращаются в прежние секреты (restore_secrets). Удалённая метка —
удалённый секрет; новый ||…||, вписанный при правке, сохраняется как есть.
"""
import re

from markupsafe import Markup

from .i18n import translate as _
from .news_format import _SPOILER_RE

_TOKEN = "WIKISECRETHIDDENTOKEN"
_LABEL_RE = re.compile(r"\|\|🔒 скрыто (\d+)\|\|")


def has_secrets(text: str | None) -> bool:
    return bool(text and _SPOILER_RE.search(text))


def hidden_for(is_internal: bool, viewer_is_admin: bool) -> bool:
    return bool(is_internal) and not viewer_is_admin


def mask_text(text: str) -> str:
    """Перед отрисовкой: секреты — в метку, которую не тронет markdown."""
    return _SPOILER_RE.sub(_TOKEN, text or "")


def unmask_html(html) -> Markup:
    badge = '<span class="wiki-secret text-muted" title="{}">🔒 {}</span>'.format(
        _("Пароль видит только администратор сайта"), _("скрыто"))
    return Markup(str(html).replace(_TOKEN, badge))


def mask_plain(text: str | None) -> str:
    """Для сравнения версий: каждый пароль — одной и той же меткой без номера."""
    return _SPOILER_RE.sub("||🔒 скрыто||", text or "")


def mask_for_edit(text: str | None) -> str:
    counter = iter(range(1, 10_000))
    return _SPOILER_RE.sub(lambda m: f"||🔒 скрыто {next(counter)}||", text or "")


def restore_secrets(new_text: str, old_text: str | None) -> str:
    """Метки ||🔒 скрыто N|| из формы — обратно в N-й секрет прежнего текста."""
    secrets = [m.group(0) for m in _SPOILER_RE.finditer(old_text or "")]

    def back(m):
        n = int(m.group(1))
        return secrets[n - 1] if 0 < n <= len(secrets) else ""

    return _LABEL_RE.sub(back, new_text or "")
