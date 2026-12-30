from pathlib import Path

import chess
import chess.svg
from django.apps import apps
from django.conf import settings
from django.contrib.messages import get_messages
from django.contrib.staticfiles.storage import staticfiles_storage
from django.urls import reverse
from django.utils import translation
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup


class HtmxLoader(FileSystemLoader):
    """
    Loads templates from the htmx directory of every installed project app.
    """
    def __init__(self) -> None:
        paths = []
        for config in apps.get_app_configs():
            htmx_dir = Path(settings.BASE_DIR) / config.label / "htmx"
            if htmx_dir.is_dir():
                paths.append(str(htmx_dir))
        super().__init__(paths)


def piece_id(symbol: str) -> str:
    piece = chess.Piece.from_symbol(symbol)
    return f"piece-{chess.COLOR_NAMES[piece.color]}-{chess.PIECE_NAMES[piece.piece_type]}"


def piece_sprite() -> Markup:
    """
    The python-chess piece set (cburnett) as SVG symbols, so the board can reference pieces with <use>.
    """
    symbols = []
    for symbol, svg in chess.svg.PIECES.items():
        symbols.append(f'<symbol id="{piece_id(symbol)}" viewBox="0 0 45 45">{svg}</symbol>')
    return Markup(f'<svg xmlns="http://www.w3.org/2000/svg" hidden>{"".join(symbols)}</svg>')


FLAGS = {
    "en": "img/flags/gb.svg",
    "nl": "img/flags/nl.svg",
}


def language_switch() -> dict:
    """
    The language to switch to from the active language. With only two languages the switch toggles between them.
    """
    current = translation.get_language()
    code, name = next(((code, name) for code, name in settings.LANGUAGES if code != current), settings.LANGUAGES[0])
    return {"code": code, "name": name, "flag": staticfiles_storage.url(FLAGS[code])}


def absolute_url(request, path: str) -> str:
    """
    The full URL of a path, for link previews in other apps. Nginx tells through X-Forwarded-Proto
    whether the visitor came in over https, which the request alone doesn't know behind the proxy.
    """
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    return f"{scheme}://{request.get_host()}{path}"


def display_name(username: str) -> str:
    """
    Usernames on pages start with a capital, keeping the rest as people typed it. A username that is an email address
    stays as it is.
    """
    if "@" in username:
        return username
    return username[:1].upper() + username[1:]


def environment(**options):
    options["loader"] = HtmxLoader()
    options.setdefault("autoescape", True)
    options["extensions"] = [*options.get("extensions", []), "jinja2.ext.i18n",
                             "waffle.jinja.WaffleExtension"]
    env = Environment(**options)
    # Newstyle gettext formats variables into messages: _("profile.title", name=username) and escapes them.
    # A literal percent sign in a message has to be written as %% because of this.
    env.install_gettext_callables(translation.gettext, translation.ngettext, newstyle=True,
                                  pgettext=translation.pgettext, npgettext=translation.npgettext)
    env.filters["display_name"] = display_name
    env.globals["static"] = staticfiles_storage.url
    env.globals["url"] = reverse
    env.globals["absolute_url"] = absolute_url
    env.globals["piece_sprite"] = piece_sprite
    env.globals["get_messages"] = get_messages
    env.globals["piece_id"] = piece_id
    env.globals["get_language"] = translation.get_language
    env.globals["language_switch"] = language_switch
    return env
